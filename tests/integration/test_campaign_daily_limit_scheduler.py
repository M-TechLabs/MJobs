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

    def test_campaign_hourly_limit_allows_one_then_denies_and_rolls_after_inclusive_hour(self):
        self._save_search("hourly-one", limits={"hourly": 1, "daily": 5})
        first = schedule_due_search_profiles(
            self.store, self.at, global_limits={"hourly": 5, "daily": 5},
        )
        self.assertEqual(
            [row["search_profile_id"] for row in first["scheduled"]],
            ["hourly-one"],
        )
        self._complete_discoveries()

        same_hour = schedule_due_search_profiles(
            self.store, self.at + timedelta(minutes=6),
            global_limits={"hourly": 5, "daily": 5},
        )
        self.assertEqual(same_hour["scheduled"], [])
        self.assertIn(
            ("hourly-one", "CAMPAIGN_HOURLY_LIMIT_REACHED"),
            self._skipped_reasons(same_hour),
        )
        exact_boundary = schedule_due_search_profiles(
            self.store, self.at + timedelta(hours=1),
            global_limits={"hourly": 5, "daily": 5},
        )
        self.assertEqual(exact_boundary["scheduled"], [])
        self.assertIn(
            ("hourly-one", "CAMPAIGN_HOURLY_LIMIT_REACHED"),
            self._skipped_reasons(exact_boundary),
        )
        rolled = schedule_due_search_profiles(
            self.store, self.at + timedelta(hours=1, seconds=1),
            global_limits={"hourly": 5, "daily": 5},
        )
        self.assertEqual(
            [row["search_profile_id"] for row in rolled["scheduled"]],
            ["hourly-one"],
        )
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

    def test_real_loop_does_not_reuse_submission_caps_or_pass_global_limits(self):
        environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/15",
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_SCHEDULER_TICK_SECONDS": "5",
            "MJOBS_SUBMISSION_HOURLY_LIMIT": "0",
            "MJOBS_SUBMISSION_DAILY_LIMIT": "0",
            "MJOBS_SUBMISSION_COMPANY_LIMIT": "0",
        }
        store, redis = Mock(), Mock()
        with patch.dict(os.environ, environment, clear=True), \
                patch.object(scheduler_module, "Store", return_value=store) as create_store, \
                patch.object(scheduler_module.Redis, "from_url", return_value=redis), \
                patch.object(scheduler_module, "scheduler_tick",
                             side_effect=SystemExit(0)) as tick:
            with self.assertRaises(SystemExit):
                scheduler_module.run_forever()
        create_store.assert_called_once_with(self.store.url)
        tick.assert_called_once_with(store, redis, interval_seconds=5)

        tick_store, tick_redis = object(), object()
        with patch.dict(os.environ, environment, clear=True), \
                patch.object(scheduler_module, "schedule_due_sources",
                             return_value={}) as schedule, \
                patch.object(scheduler_module, "publish_scheduler_heartbeat"):
            scheduler_module.scheduler_tick(tick_store, tick_redis, at=self.at)
        schedule.assert_called_once_with(tick_store, self.at)

    def test_plain_saved_search_keeps_prior_behavior_outside_campaign_limits(self):
        self._save_search("plain-search", interval_seconds=300)
        compose_limits = {
            "MJOBS_SUBMISSION_HOURLY_LIMIT": "3",
            "MJOBS_SUBMISSION_DAILY_LIMIT": "10",
            "MJOBS_SUBMISSION_COMPANY_LIMIT": "1",
            "MJOBS_DISCOVERY_HOURLY_LIMIT": "0",
            "MJOBS_DISCOVERY_DAILY_LIMIT": "0",
        }
        with patch.dict(os.environ, compose_limits, clear=False), \
                patch.object(scheduler_module, "publish_scheduler_heartbeat"):
            for offset_minutes in (0, 6, 12, 18):
                result = scheduler_module.scheduler_tick(
                    self.store, object(), at=self.at + timedelta(minutes=offset_minutes),
                )
                self.assertEqual(
                    [row["search_profile_id"]
                     for row in result["saved_searches"]["scheduled"]],
                    ["plain-search"],
                )
                self._complete_discoveries()

        with patch.dict(os.environ, {
            **compose_limits,
            "MJOBS_SUBMISSION_HOURLY_LIMIT": "0",
            "MJOBS_SUBMISSION_DAILY_LIMIT": "0",
        }, clear=False), patch.object(scheduler_module, "publish_scheduler_heartbeat"):
            zero_caps = scheduler_module.scheduler_tick(
                self.store, object(), at=self.at + timedelta(minutes=24),
            )
        self.assertEqual(
            [row["search_profile_id"]
             for row in zero_caps["saved_searches"]["scheduled"]],
            ["plain-search"],
        )
        self._complete_discoveries()

        explicit = schedule_due_search_profiles(
            self.store, self.at + timedelta(hours=2), global_limits={"daily": 0},
        )
        self.assertEqual(
            [row["search_profile_id"] for row in explicit["scheduled"]],
            ["plain-search"],
        )

        with self.store.engine.connect() as connection:
            payload = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.action == "SEARCH_PROFILE_SCHEDULE_ENQUEUED",
                m.audit.c.entity_id == "plain-search",
            ).order_by(m.audit.c.timestamp)).scalars().first()
        self.assertNotIn("campaign", payload)

    def test_discovery_env_defaults_validation_and_entrypoint_wiring(self):
        base_environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/15",
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_SCHEDULER_TICK_SECONDS": "5",
            "MJOBS_SUBMISSION_HOURLY_LIMIT": "0",
            "MJOBS_SUBMISSION_DAILY_LIMIT": "0",
            "MJOBS_SUBMISSION_COMPANY_LIMIT": "0",
        }
        for extra in (
            {},
            {"MJOBS_DISCOVERY_HOURLY_LIMIT": "", "MJOBS_DISCOVERY_DAILY_LIMIT": ""},
        ):
            with self.subTest(extra=extra):
                store, redis = Mock(), Mock()
                with patch.dict(os.environ, {**base_environment, **extra}, clear=True), \
                        patch.object(scheduler_module, "Store", return_value=store), \
                        patch.object(scheduler_module.Redis, "from_url", return_value=redis), \
                        patch.object(scheduler_module, "scheduler_tick",
                                     side_effect=SystemExit(0)) as tick:
                    with self.assertRaises(SystemExit):
                        scheduler_module.run_forever()
                tick.assert_called_once_with(store, redis, interval_seconds=5)

        configured = {
            **base_environment,
            "MJOBS_DISCOVERY_HOURLY_LIMIT": "0",
            "MJOBS_DISCOVERY_DAILY_LIMIT": "10000",
        }
        store, redis = Mock(), Mock()
        with patch.dict(os.environ, configured, clear=True), \
                patch.object(scheduler_module, "Store", return_value=store), \
                patch.object(scheduler_module.Redis, "from_url", return_value=redis), \
                patch.object(scheduler_module, "scheduler_tick",
                             side_effect=SystemExit(0)) as tick:
            with self.assertRaises(SystemExit):
                scheduler_module.run_forever()
        tick.assert_called_once_with(
            store, redis, interval_seconds=5,
            global_limits={"hourly": 0, "daily": 10000},
        )

        tick_store, tick_redis = object(), object()
        with patch.dict(os.environ, {
            **base_environment,
            "MJOBS_DISCOVERY_HOURLY_LIMIT": "",
            "MJOBS_DISCOVERY_DAILY_LIMIT": "5",
        }, clear=True), \
                patch.object(scheduler_module, "schedule_due_sources",
                             return_value={}) as schedule, \
                patch.object(scheduler_module, "publish_scheduler_heartbeat"):
            scheduler_module.scheduler_tick(tick_store, tick_redis, at=self.at)
        schedule.assert_called_once_with(
            tick_store, self.at,
            global_limits={"hourly": None, "daily": 5},
        )

        invalid_values = ("-1", "10001", "1.5", "abc", " 1", "1 ", "1_0")
        for name in ("MJOBS_DISCOVERY_HOURLY_LIMIT", "MJOBS_DISCOVERY_DAILY_LIMIT"):
            for value in invalid_values:
                with self.subTest(name=name, value=value):
                    with patch.dict(os.environ, {**base_environment, name: value}, clear=True), \
                            patch.object(scheduler_module, "Store") as create_store, \
                            patch.object(scheduler_module.Redis, "from_url") as create_redis:
                        with self.assertRaises(ValueError) as caught:
                            scheduler_module.run_forever()
                    self.assertEqual(str(caught.exception), f"{name}_INVALID")
                    create_store.assert_not_called()
                    create_redis.assert_not_called()

        with patch.dict(os.environ, {
            **base_environment, "MJOBS_DISCOVERY_DAILY_LIMIT": "10001",
        }, clear=True), patch.object(scheduler_module, "schedule_due_sources") as schedule:
            with self.assertRaises(ValueError):
                scheduler_module.scheduler_tick(object(), object())
        schedule.assert_not_called()

    def test_discovery_env_caps_apply_to_campaign_lanes_and_include_ceilings(self):
        self._save_search("env-global", source_ids=[self.source_a], limits={"daily": 5})
        with patch.dict(os.environ, {"MJOBS_DISCOVERY_DAILY_LIMIT": "1"},
                        clear=False), \
                patch.object(scheduler_module, "publish_scheduler_heartbeat"):
            first = scheduler_module.scheduler_tick(self.store, object(), at=self.at)
            self.assertEqual(
                [row["search_profile_id"]
                 for row in first["saved_searches"]["scheduled"]],
                ["env-global"],
            )
            self._complete_discoveries()
            second = scheduler_module.scheduler_tick(
                self.store, object(), at=self.at + timedelta(minutes=6),
            )
        self.assertEqual(second["saved_searches"]["scheduled"], [])
        self.assertIn(
            ("env-global", "GLOBAL_DAILY_LIMIT_REACHED"),
            self._skipped_reasons(second["saved_searches"]),
        )

        self._save_search(
            "env-ceiling", profile_id="other", source_ids=[self.source_b],
            limits={"daily": 1},
        )
        with patch.dict(os.environ, {"MJOBS_DISCOVERY_DAILY_LIMIT": "5"},
                        clear=False), \
                patch.object(scheduler_module, "publish_scheduler_heartbeat"):
            allowed = scheduler_module.scheduler_tick(
                self.store, object(), at=self.at + timedelta(minutes=12),
            )
            self.assertIn(
                "env-ceiling",
                {row["search_profile_id"]
                 for row in allowed["saved_searches"]["scheduled"]},
            )
            self._complete_discoveries()
            ceiling = scheduler_module.scheduler_tick(
                self.store, object(), at=self.at + timedelta(minutes=18),
            )
        self._complete_discoveries()
        self.assertIn(
            ("env-ceiling", "CAMPAIGN_DAILY_LIMIT_REACHED"),
            self._skipped_reasons(ceiling["saved_searches"]),
        )

        with patch.dict(os.environ, {"MJOBS_DISCOVERY_DAILY_LIMIT": "0"},
                        clear=False), \
                patch.object(scheduler_module, "publish_scheduler_heartbeat"):
            denied = scheduler_module.scheduler_tick(
                self.store, object(), at=self.at + timedelta(minutes=24),
            )
        self.assertIn(
            ("env-global", "GLOBAL_DAILY_LIMIT_REACHED"),
            self._skipped_reasons(denied["saved_searches"]),
        )

    def test_shared_config_reserves_discovery_keys_for_scheduler_runtime(self):
        import yaml
        root = Path(__file__).resolve().parents[2]
        env_text = (root / ".env.example").read_text(encoding="utf-8")
        self.assertIn("\nMJOBS_DISCOVERY_HOURLY_LIMIT=\n", f"\n{env_text}\n")
        self.assertIn("\nMJOBS_DISCOVERY_DAILY_LIMIT=\n", f"\n{env_text}\n")
        compose = yaml.safe_load((root / "compose.yml").read_text(encoding="utf-8"))
        runtime_env = compose["x-runtime"]["environment"]
        self.assertNotIn("MJOBS_DISCOVERY_HOURLY_LIMIT", runtime_env)
        self.assertNotIn("MJOBS_DISCOVERY_DAILY_LIMIT", runtime_env)
        scheduler_env = compose["services"]["scheduler"]["environment"]
        self.assertEqual(
            scheduler_env["MJOBS_DISCOVERY_HOURLY_LIMIT"],
            "${MJOBS_DISCOVERY_HOURLY_LIMIT:-}",
        )
        self.assertEqual(
            scheduler_env["MJOBS_DISCOVERY_DAILY_LIMIT"],
            "${MJOBS_DISCOVERY_DAILY_LIMIT:-}",
        )
        self.assertIn("MJOBS_SUBMISSION_DAILY_LIMIT", scheduler_env)
        for name in ("api", "worker", "source-worker", "document-worker",
                     "company-discovery-worker", "ai-worker"):
            with self.subTest(service=name):
                environment = compose["services"][name]["environment"]
                self.assertNotIn("MJOBS_DISCOVERY_HOURLY_LIMIT", environment)
                self.assertNotIn("MJOBS_DISCOVERY_DAILY_LIMIT", environment)
        area_text = (root / "services" / "discovery" / "AREA.md").read_text(encoding="utf-8")
        self.assertIn("MJOBS_DISCOVERY_HOURLY_LIMIT", area_text)
        self.assertIn("MJOBS_DISCOVERY_DAILY_LIMIT", area_text)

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
