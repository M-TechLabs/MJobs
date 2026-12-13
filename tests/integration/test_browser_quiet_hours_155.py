"""Durable quiet-hours admission for scheduled browser discovery; SQLite only."""
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources.collect import configure_source
from workers.browser_quiet_hours import CONFIG_ENV, is_quiet, quiet_hours_policy
from workers.dispatch import _pending_operations, enqueue_operation
from workers.operations import claim
from tests.integration.test_spine import PROFILE


_WINDOW = '{"enabled":true,"time_zone":"UTC","start_local":"22:00","end_local":"07:00"}'
_QUIET_START = datetime(2026, 12, 13, 22, tzinfo=timezone.utc)
_QUIET_MIDDLE = datetime(2026, 12, 14, 6, 59, tzinfo=timezone.utc)
_QUIET_END = datetime(2026, 12, 14, 7, tzinfo=timezone.utc)
_UNSET = object()


class BrowserQuietHours155Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        browser_origins = patch.dict(os.environ, {
            "MJOBS_BROWSER_COLLECTION_ORIGINS": (
                '{"quiet-fixture":"https://browser.quiet.example"}'
            ),
        })
        browser_origins.start()
        self.addCleanup(browser_origins.stop)
        database_path = Path(self.directory.name) / "browser-quiet.db"
        self.database_url = f"sqlite:///{database_path.as_posix()}"
        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(PROFILE)
        self.browser_source_id = configure_source(
            self.store, "quiet-fixture", provider="browser", jitter_seconds=0,
        )
        self.feed_source_id = configure_source(
            self.store, "quiet-feed-fixture", provider="remoteok", jitter_seconds=0,
        )

    def enqueue(self, source_id, *, scheduler=_UNSET, task_key):
        params = {
            "source_id": source_id,
            "profile_ids": ["fixture"],
            "scheduled_for": "quiet-hours-fixture",
        }
        if scheduler is not _UNSET:
            params["scheduler"] = scheduler
            if scheduler == "saved-search-v1":
                params["search_profile_id"] = "quiet-search-fixture"
        return enqueue_operation(
            self.store, "DISCOVER", "fixture", params, task_key=task_key,
        )

    def operation(self, operation_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())

    def test_scheduled_browser_markers_stay_queued_and_resume_after_restart(self):
        source_policy_id = self.enqueue(
            self.browser_source_id, scheduler="source-policy-v1", task_key="quiet-source-policy",
        )
        saved_search_id = self.enqueue(
            self.browser_source_id, scheduler="saved-search-v1", task_key="quiet-saved-search",
        )

        with patch.dict(os.environ, {CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
            self.assertTrue(is_quiet())
            with self.store.engine.connect() as connection:
                self.assertEqual(_pending_operations(connection), [])
            self.assertIsNone(claim(self.store, source_policy_id))
            self.assertIsNone(claim(self.store, saved_search_id))

        for operation_id in (source_policy_id, saved_search_id):
            row = self.operation(operation_id)
            self.assertEqual(row["state"], "QUEUED")
            self.assertEqual(row["attempt_count"], 0)
            self.assertIsNone(row["lease_expires_at"])
        with self.store.engine.connect() as connection:
            last_attempt = connection.execute(select(m.job_sources.c.last_attempt).where(
                m.job_sources.c.id == self.browser_source_id,
            )).scalar_one()
        self.assertIsNone(last_attempt)

        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        with patch.dict(os.environ, {CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_MIDDLE):
            with self.store.engine.connect() as connection:
                self.assertEqual(_pending_operations(connection), [])

        # The local end is exclusive, so the first post-window dispatcher pass
        # sees both durable operations and the worker can claim each once.
        with patch.dict(os.environ, {CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_END):
            self.assertFalse(is_quiet())
            with self.store.engine.connect() as connection:
                self.assertCountEqual(
                    [row["id"] for row in _pending_operations(connection)],
                    [source_policy_id, saved_search_id],
                )
            for operation_id in (source_policy_id, saved_search_id):
                claimed = claim(self.store, operation_id)
                self.assertEqual(claimed["id"], operation_id)
                self.assertEqual(claimed["attempt_count"], 1)

    def test_manual_and_nonbrowser_discovery_are_not_gated(self):
        manual_browser_id = self.enqueue(
            self.browser_source_id, task_key="manual-browser-no-scheduler-marker",
        )
        null_marker_browser_id = self.enqueue(
            self.browser_source_id, scheduler=None, task_key="manual-browser-null-scheduler-marker",
        )
        scheduled_feed_id = self.enqueue(
            self.feed_source_id, scheduler="source-policy-v1", task_key="scheduled-feed",
        )
        with patch.dict(os.environ, {CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
            with self.store.engine.connect() as connection:
                visible = {row["id"] for row in _pending_operations(connection)}
            self.assertEqual(visible, {manual_browser_id, null_marker_browser_id, scheduled_feed_id})
            self.assertEqual(claim(self.store, manual_browser_id)["id"], manual_browser_id)
            self.assertEqual(claim(self.store, null_marker_browser_id)["id"], null_marker_browser_id)
            # DISCOVER shares a default two-operation claim limit across source
            # types. The feed remains visible here; its claimability is covered
            # in the separate malformed-policy case with one browser claim.

    def test_malformed_persisted_scheduler_markers_remain_dispatchable(self):
        operation_ids = [
            self.enqueue(self.browser_source_id, task_key=f"malformed-{kind}")
            for kind in ("array", "object")
        ]
        with self.store.engine.begin() as connection:
            for operation_id, marker in zip(operation_ids, (["source-policy-v1"], {"marker": "source-policy-v1"})):
                connection.execute(m.operations.update().where(
                    m.operations.c.id == operation_id,
                ).values(params={
                    "source_id": self.browser_source_id,
                    "scheduler": marker,
                    "profile_ids": ["fixture"],
                }))

        with (patch.dict(os.environ, {CONFIG_ENV: _WINDOW}),
              patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START)):
            with self.store.engine.connect() as connection:
                self.assertCountEqual(
                    [row["id"] for row in _pending_operations(connection)], operation_ids,
                )
            for operation_id in operation_ids:
                self.assertEqual(claim(self.store, operation_id)["id"], operation_id)

    def test_default_disabled_and_malformed_configuration_are_scoped(self):
        scheduled_browser_id = self.enqueue(
            self.browser_source_id, scheduler="saved-search-v1", task_key="config-browser",
        )
        manual_browser_id = self.enqueue(
            self.browser_source_id, task_key="config-manual-browser",
        )
        scheduled_feed_id = self.enqueue(
            self.feed_source_id, scheduler="source-policy-v1", task_key="config-feed",
        )
        disabled = {CONFIG_ENV: '{"enabled":false}'}

        # An absent or explicitly disabled policy retains ordinary dispatch.
        for environment in ({}, disabled):
            with self.subTest(environment="disabled"), \
                    patch.dict(os.environ):
                os.environ.pop(CONFIG_ENV, None)
                os.environ.update(environment)
                with patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
                    self.assertFalse(is_quiet())
                    with self.store.engine.connect() as connection:
                        self.assertCountEqual(
                            [row["id"] for row in _pending_operations(connection)],
                            [scheduled_browser_id, manual_browser_id, scheduled_feed_id],
                        )

        malformed = '{"enabled":true,"time_zone":"Private/Value","start_local":"22:00","end_local":"07:00"}'
        with patch.dict(os.environ, {CONFIG_ENV: malformed}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
            self.assertTrue(is_quiet())
            with self.store.engine.connect() as connection:
                self.assertCountEqual(
                    [row["id"] for row in _pending_operations(connection)],
                    [manual_browser_id, scheduled_feed_id],
                )
            self.assertIsNone(claim(self.store, scheduled_browser_id))
            with self.assertRaisesRegex(ValueError, "^BROWSER_QUIET_HOURS_CONFIG_INVALID$") as error:
                quiet_hours_policy({CONFIG_ENV: malformed})
            self.assertNotIn("Private/Value", str(error.exception))
            self.assertEqual(claim(self.store, manual_browser_id)["id"], manual_browser_id)
            self.assertEqual(claim(self.store, scheduled_feed_id)["id"], scheduled_feed_id)


if __name__ == "__main__":
    unittest.main()
