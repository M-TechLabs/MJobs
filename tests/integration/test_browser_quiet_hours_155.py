"""Durable quiet-hours admission for scheduled browser discovery; SQLite only."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.browser_diagnostic import (
    bind_browser_collection_admission,
    queue_browser_collection_diagnostic,
)
from services.discovery.sources.collect import configure_source
from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY
from workers.browser_quiet_hours import (
    APPLICATION_BROWSER_CONFIG_ENV,
    CONFIG_ENV,
    DOCUMENT_CONFIG_ENV,
    HIGH_CPU_CONFIG_ENV,
    HIGH_CPU_KINDS,
    high_cpu_clause,
    is_application_browser_quiet,
    is_document_quiet,
    is_high_cpu_quiet,
    _load_policy,
    is_quiet,
    quiet_hours_policy,
    should_defer_high_cpu,
)
from workers.dispatch import _pending_operations, enqueue_operation
from workers.operations import claim
from tests.ai_processing_fixture import with_ai_processing
from tests.integration.test_spine import PROFILE


_WINDOW = '{"enabled":true,"time_zone":"UTC","start_local":"22:00","end_local":"07:00"}'
_CHICAGO_WINDOW = (
    '{"enabled":true,"time_zone":"America/Chicago",'
    '"start_local":"22:00","end_local":"07:00"}'
)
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
        self.store.save_profile(with_ai_processing(PROFILE))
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

    def _authorized_browser_diagnostic(self, task_key):
        """Build a terminal parent with the real source admission binding, then queue a child."""
        with self.store.engine.connect() as connection:
            profile = dict(connection.execute(select(
                m.profiles.c.id, m.profiles.c.version,
            ).where(m.profiles.c.id == "fixture")).mappings().one())
            source = dict(connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == self.browser_source_id,
            )).mappings().one())
        collection_contract = {
            "expected_count": 0,
            "tail_key": "id",
            "expected_tail": None,
            "required_item_fields": ["id"],
        }
        binding = bind_browser_collection_admission(
            profile=profile,
            source=source,
            max_pages=1,
            collection_contract=collection_contract,
            search_profile=None,
            source_registry=DEFAULT_SOURCE_ADAPTER_REGISTRY,
        )
        self.assertIsNotNone(binding)
        parent_id = enqueue_operation(
            self.store,
            "DISCOVER",
            "fixture",
            {
                "source_id": self.browser_source_id,
                "profile_version": profile["version"],
                "max_pages": 1,
                "collection_contract": collection_contract,
                "browser_admission_binding": binding,
            },
            task_key=task_key,
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == parent_id,
            ).values(state="COMPLETED", attempt_count=1, completed_at="2026-12-13T21:00:00+00:00"))
        child = queue_browser_collection_diagnostic(
            self.store,
            profile_id="fixture",
            parent_operation_id=parent_id,
            source_registry=DEFAULT_SOURCE_ADAPTER_REGISTRY,
        )
        return parent_id, child["operation_id"]

    def test_queued_diagnostic_obeys_browser_quiet_hours_and_revalidates_after_window(self):
        parent_id, diagnostic_id = self._authorized_browser_diagnostic("quiet-diagnostic-parent")
        stale_parent_id, stale_diagnostic_id = self._authorized_browser_diagnostic(
            "quiet-stale-diagnostic-parent",
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == stale_parent_id,
            ).values(attempt_count=2))

        with patch.dict(os.environ, {CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
            with self.store.engine.connect() as connection:
                pending = {row["id"] for row in _pending_operations(connection)}
            self.assertNotIn(diagnostic_id, pending)
            self.assertNotIn(stale_diagnostic_id, pending)
            self.assertIsNone(claim(self.store, diagnostic_id))
            self.assertIsNone(claim(self.store, stale_diagnostic_id))
            for operation_id in (diagnostic_id, stale_diagnostic_id):
                row = self.operation(operation_id)
                self.assertEqual(row["state"], "QUEUED")
                self.assertEqual(row["attempt_count"], 0)
                self.assertIsNone(row["lease_expires_at"])
                self.assertIsNone(row["next_attempt_at"])

        with patch.dict(os.environ, {CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_END):
            with self.store.engine.connect() as connection:
                pending = {row["id"] for row in _pending_operations(connection)}
            self.assertIn(diagnostic_id, pending)
            self.assertIn(stale_diagnostic_id, pending)
            self.assertIsNone(claim(self.store, stale_diagnostic_id))
            self.assertEqual(self.operation(stale_diagnostic_id)["state"], "BLOCKED")
            self.assertEqual(
                self.operation(stale_diagnostic_id)["error"],
                "BROWSER_DIAGNOSTIC_PARENT_ATTEMPT_MISMATCH",
            )
            with self.store.engine.connect() as connection:
                refusal_audit = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == stale_diagnostic_id,
                    m.audit.c.action == "BROWSER_COLLECTION_DIAGNOSTIC_REFUSED",
                )).scalar_one()
            self.assertEqual(refusal_audit["reason"], "BROWSER_DIAGNOSTIC_PARENT_ATTEMPT_MISMATCH")
            claimed = claim(self.store, diagnostic_id)
            self.assertEqual(claimed["id"], diagnostic_id)
            self.assertEqual(claimed["attempt_count"], 1)
            self.assertEqual(claimed["params"]["parent_operation_id"], parent_id)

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

    def test_overnight_iana_and_same_day_boundary_equality(self):
        overnight_env = {
            CONFIG_ENV: '{"enabled":true,"time_zone":"America/Chicago","start_local":"22:00","end_local":"07:00"}',
        }
        # In December (CST = UTC-6): 22:00 CST = 04:00Z next day, 07:00 CST = 13:00Z.
        overnight_cases = [
            (datetime(2026, 12, 14, 3, 59, 59, tzinfo=timezone.utc), False),
            (datetime(2026, 12, 14, 4, 0, 0, tzinfo=timezone.utc), True),
            (datetime(2026, 12, 14, 6, 0, 0, tzinfo=timezone.utc), True),
            (datetime(2026, 12, 14, 12, 59, 59, tzinfo=timezone.utc), True),
            (datetime(2026, 12, 14, 13, 0, 0, tzinfo=timezone.utc), False),
        ]
        for instant, expected in overnight_cases:
            with self.subTest(window="overnight-chicago", instant=instant.isoformat()):
                self.assertEqual(is_quiet(at=instant, environ=overnight_env), expected)

        same_day_env = {
            CONFIG_ENV: '{"enabled":true,"time_zone":"UTC","start_local":"09:00","end_local":"17:00"}',
        }
        same_day_cases = [
            (datetime(2026, 12, 14, 8, 59, 59, tzinfo=timezone.utc), False),
            (datetime(2026, 12, 14, 9, 0, 0, tzinfo=timezone.utc), True),
            (datetime(2026, 12, 14, 16, 59, 59, tzinfo=timezone.utc), True),
            (datetime(2026, 12, 14, 17, 0, 0, tzinfo=timezone.utc), False),
        ]
        for instant, expected in same_day_cases:
            with self.subTest(window="same-day-utc", instant=instant.isoformat()):
                self.assertEqual(is_quiet(at=instant, environ=same_day_env), expected)

    def test_future_next_attempt_at_defers_across_quiet_hours_and_replays_after_end(self):
        due_in_quiet = _QUIET_START + timedelta(minutes=30)
        due_after_quiet = _QUIET_END + timedelta(minutes=30)

        in_quiet_id = self.enqueue(
            self.browser_source_id, scheduler="source-policy-v1", task_key="future-in-quiet",
        )
        after_quiet_id = self.enqueue(
            self.browser_source_id, scheduler="saved-search-v1", task_key="future-after-quiet",
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == in_quiet_id,
            ).values(next_attempt_at=due_in_quiet.isoformat()))
            connection.execute(update(m.operations).where(
                m.operations.c.id == after_quiet_id,
            ).values(next_attempt_at=due_after_quiet.isoformat()))

        before_quiet = _QUIET_START - timedelta(minutes=5)
        with patch.dict(os.environ, {CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=before_quiet), \
                patch("workers.dispatch.now", return_value=before_quiet.isoformat()), \
                patch("workers.operations.now", return_value=before_quiet.isoformat()):
            self.assertFalse(is_quiet())
            with self.store.engine.connect() as connection:
                self.assertEqual(_pending_operations(connection), [])
            self.assertIsNone(claim(self.store, in_quiet_id))
            self.assertIsNone(claim(self.store, after_quiet_id))

        # First operation becomes due during quiet hours, so quiet hours holds it.
        with patch.dict(os.environ, {CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=due_in_quiet), \
                patch("workers.dispatch.now", return_value=due_in_quiet.isoformat()), \
                patch("workers.operations.now", return_value=due_in_quiet.isoformat()):
            self.assertTrue(is_quiet())
            with self.store.engine.connect() as connection:
                self.assertEqual(_pending_operations(connection), [])
            self.assertIsNone(claim(self.store, in_quiet_id))

        # At _QUIET_END, only the operation whose next_attempt_at has passed replays;
        # the future-scheduled operation remains deferred until due_after_quiet.
        with patch.dict(os.environ, {CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_END), \
                patch("workers.dispatch.now", return_value=_QUIET_END.isoformat()), \
                patch("workers.operations.now", return_value=_QUIET_END.isoformat()):
            self.assertFalse(is_quiet())
            with self.store.engine.connect() as connection:
                self.assertEqual(
                    [row["id"] for row in _pending_operations(connection)],
                    [in_quiet_id],
                )
            self.assertIsNone(claim(self.store, after_quiet_id))
            claimed = claim(self.store, in_quiet_id)
            self.assertEqual(claimed["id"], in_quiet_id)
            self.assertEqual(claimed["attempt_count"], 1)

    def test_document_worker_quiet_hours_gates_only_queued_document_kinds(self):
        prepare_id = enqueue_operation(
            self.store, "PREPARE", "fixture", {}, task_key="doc-quiet-prepare",
        )
        extract_id = enqueue_operation(
            self.store, "RESUME_EXTRACT_QUEUED", "fixture", {"resume_id": "r1"},
            task_key="doc-quiet-extract",
        )
        compare_id = enqueue_operation(
            self.store, "UPLOADED_RESUME_COMPARE_QUEUED", "fixture", {"resume_id": "r1"},
            task_key="doc-quiet-compare",
        )
        unrelated_id = self.enqueue(
            self.browser_source_id, task_key="doc-quiet-unrelated-discover",
        )
        document_ids = [prepare_id, extract_id, compare_id]
        initial_rows = {op_id: self.operation(op_id) for op_id in document_ids}

        # Unconfigured, truly empty (Compose default), and explicitly disabled
        # policies leave document work eligible.
        for environment in ({}, {DOCUMENT_CONFIG_ENV: ""}, {DOCUMENT_CONFIG_ENV: '{"enabled":false}'}):
            with self.subTest(environment=environment), patch.dict(os.environ):
                os.environ.pop(DOCUMENT_CONFIG_ENV, None)
                os.environ.update(environment)
                with patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
                    self.assertFalse(is_document_quiet())
                    with self.store.engine.connect() as connection:
                        self.assertCountEqual(
                            [row["id"] for row in _pending_operations(connection)],
                            [*document_ids, unrelated_id],
                        )
        # Browser quiet hours retains its existing fail-closed behavior on empty string.
        self.assertTrue(is_quiet(at=_QUIET_START, environ={CONFIG_ENV: ""}))

        before_window = _QUIET_START - timedelta(minutes=1)
        with patch.dict(os.environ, {DOCUMENT_CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=before_window):
            self.assertFalse(is_document_quiet())
            with self.store.engine.connect() as connection:
                self.assertCountEqual(
                    [row["id"] for row in _pending_operations(connection)],
                    [*document_ids, unrelated_id],
                )

        # Inside the configured window, only the 3 queued document kinds are deferred;
        # unrelated operations remain dispatchable and claimable.
        for instant in (_QUIET_START, _QUIET_MIDDLE):
            with patch.dict(os.environ, {DOCUMENT_CONFIG_ENV: _WINDOW}), \
                    patch("workers.browser_quiet_hours._utc_now", return_value=instant):
                self.assertTrue(is_document_quiet())
                self.assertFalse(is_quiet())
                with self.store.engine.connect() as connection:
                    self.assertEqual(
                        [row["id"] for row in _pending_operations(connection)],
                        [unrelated_id],
                    )
                for op_id in document_ids:
                    self.assertIsNone(claim(self.store, op_id))

        for op_id in document_ids:
            row = self.operation(op_id)
            self.assertEqual(row["state"], "QUEUED")
            self.assertEqual(row["attempt_count"], 0)
            self.assertIsNone(row["lease_expires_at"])
            self.assertIsNone(row["last_attempt_at"])
            self.assertEqual(row["updated_at"], initial_rows[op_id]["updated_at"])

        # After the window ends, all 3 durable document operations resume and claim once.
        with patch.dict(os.environ, {DOCUMENT_CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_END):
            self.assertFalse(is_document_quiet())
            with self.store.engine.connect() as connection:
                self.assertCountEqual(
                    [row["id"] for row in _pending_operations(connection)],
                    [*document_ids, unrelated_id],
                )
            for op_id in document_ids:
                claimed = claim(self.store, op_id)
                self.assertEqual(claimed["id"], op_id)
                self.assertEqual(claimed["attempt_count"], 1)
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(
                        m.operations.c.id == op_id,
                    ).values(state="COMPLETED"))
            self.assertEqual(claim(self.store, unrelated_id)["id"], unrelated_id)

    def test_document_worker_malformed_opt_in_fails_closed_for_document_kinds_only(self):
        prepare_id = enqueue_operation(
            self.store, "PREPARE", "fixture", {}, task_key="doc-malformed-prepare",
        )
        extract_id = enqueue_operation(
            self.store, "RESUME_EXTRACT_QUEUED", "fixture", {"resume_id": "r2"},
            task_key="doc-malformed-extract",
        )
        compare_id = enqueue_operation(
            self.store, "UPLOADED_RESUME_COMPARE_QUEUED", "fixture", {"resume_id": "r2"},
            task_key="doc-malformed-compare",
        )
        scheduled_browser_id = self.enqueue(
            self.browser_source_id, scheduler="source-policy-v1", task_key="doc-malformed-browser",
        )
        malformed_inputs = (
            " ",
            '{"enabled":true,"time_zone":"Private/Value","start_local":"22:00","end_local":"07:00"}',
        )
        for malformed in malformed_inputs:
            with self.subTest(malformed=malformed), \
                    patch.dict(os.environ, {DOCUMENT_CONFIG_ENV: malformed}), \
                    patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
                self.assertTrue(is_document_quiet())
                self.assertFalse(is_quiet())
                with self.store.engine.connect() as connection:
                    self.assertEqual(
                        [row["id"] for row in _pending_operations(connection)],
                        [scheduled_browser_id],
                    )
                for op_id in (prepare_id, extract_id, compare_id):
                    self.assertIsNone(claim(self.store, op_id))
        # The document policy has no public raiser; its typed code is checked
        # through the same bounded loader and must not echo the malformed value.
        with self.assertRaisesRegex(ValueError, "^DOCUMENT_QUIET_HOURS_CONFIG_INVALID$") as error:
            _load_policy(DOCUMENT_CONFIG_ENV, "DOCUMENT_QUIET_HOURS_CONFIG_INVALID",
                         environ={DOCUMENT_CONFIG_ENV: malformed_inputs[1]})
        self.assertNotIn("Private/Value", str(error.exception))
        with patch.dict(os.environ, {DOCUMENT_CONFIG_ENV: malformed_inputs[1]}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
            self.assertEqual(claim(self.store, scheduled_browser_id)["id"], scheduled_browser_id)

    def test_application_browser_quiet_hours_gates_only_chromium_kinds_independently(self):
        dry_run_id = enqueue_operation(
            self.store, "APPLICATION_DRY_RUN", "fixture", {}, task_key="app-quiet-dry-run",
        )
        apply_mock_id = enqueue_operation(
            self.store, "APPLY_MOCK", "fixture", {}, task_key="app-quiet-apply-mock",
        )
        form_review_id = enqueue_operation(
            self.store, "APPLICATION_FORM_REVIEW", "fixture", {}, task_key="app-quiet-form-review",
        )
        prepare_id = enqueue_operation(
            self.store, "PREPARE", "fixture", {}, task_key="app-quiet-prepare",
        )
        manual_discover_id = self.enqueue(
            self.browser_source_id, task_key="app-quiet-manual-discover",
        )
        app_browser_ids = [dry_run_id, apply_mock_id]
        unaffected_ids = [form_review_id, prepare_id, manual_discover_id]
        initial_rows = {op_id: self.operation(op_id) for op_id in app_browser_ids}

        # Unconfigured, truly empty (Compose default), and explicitly disabled keep all eligible.
        for environment in ({}, {APPLICATION_BROWSER_CONFIG_ENV: ""}, {APPLICATION_BROWSER_CONFIG_ENV: '{"enabled":false}'}):
            with self.subTest(environment=environment), patch.dict(os.environ):
                os.environ.pop(APPLICATION_BROWSER_CONFIG_ENV, None)
                os.environ.update(environment)
                with patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
                    self.assertFalse(is_application_browser_quiet())
                    with self.store.engine.connect() as connection:
                        self.assertCountEqual(
                            [row["id"] for row in _pending_operations(connection)],
                            [*app_browser_ids, *unaffected_ids],
                        )

        # Active document/browser-collection windows do not gate application-browser kinds.
        with patch.dict(os.environ, {CONFIG_ENV: _WINDOW, DOCUMENT_CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
            self.assertFalse(is_application_browser_quiet())
            with self.store.engine.connect() as connection:
                self.assertCountEqual(
                    [row["id"] for row in _pending_operations(connection)],
                    [*app_browser_ids, form_review_id, manual_discover_id],
                )

        # Inside application-browser quiet window, only APPLICATION_DRY_RUN and APPLY_MOCK
        # are deferred; HTTP-only APPLICATION_FORM_REVIEW, PREPARE, and manual DISCOVER stay eligible.
        for instant in (_QUIET_START, _QUIET_MIDDLE):
            with patch.dict(os.environ, {APPLICATION_BROWSER_CONFIG_ENV: _WINDOW}), \
                    patch("workers.browser_quiet_hours._utc_now", return_value=instant):
                self.assertTrue(is_application_browser_quiet())
                self.assertFalse(is_quiet())
                self.assertFalse(is_document_quiet())
                with self.store.engine.connect() as connection:
                    self.assertCountEqual(
                        [row["id"] for row in _pending_operations(connection)],
                        unaffected_ids,
                    )
                for op_id in app_browser_ids:
                    self.assertIsNone(claim(self.store, op_id))

        for op_id in app_browser_ids:
            row = self.operation(op_id)
            self.assertEqual(row["state"], "QUEUED")
            self.assertEqual(row["attempt_count"], 0)
            self.assertIsNone(row["lease_expires_at"])
            self.assertIsNone(row["last_attempt_at"])
            self.assertEqual(row["updated_at"], initial_rows[op_id]["updated_at"])
            self.assertFalse(row["cancel_requested"])

        # Exact exclusive end replays eligible APPLICATION_DRY_RUN and APPLY_MOCK, while
        # cancelled operations and ambiguous prior submissions (REVIEW_REQUIRED) are never revived.
        cancelled_dry_run_id = enqueue_operation(
            self.store, "APPLICATION_DRY_RUN", "fixture", {}, task_key="app-quiet-cancelled",
        )
        prior_apply_id = enqueue_operation(
            self.store, "APPLY_MOCK", "fixture", {}, task_key="app-quiet-prior-apply",
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == cancelled_dry_run_id,
            ).values(cancel_requested=True))
            connection.execute(update(m.operations).where(
                m.operations.c.id == prior_apply_id,
            ).values(state="REVIEW_REQUIRED", attempt_count=1))

        with patch.dict(os.environ, {APPLICATION_BROWSER_CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_END):
            self.assertFalse(is_application_browser_quiet())
            with self.store.engine.connect() as connection:
                self.assertCountEqual(
                    [row["id"] for row in _pending_operations(connection)],
                    [*app_browser_ids, *unaffected_ids, cancelled_dry_run_id],
                )
            self.assertIsNone(claim(self.store, cancelled_dry_run_id))
            self.assertIsNone(claim(self.store, prior_apply_id))
            self.assertEqual(self.operation(prior_apply_id)["state"], "REVIEW_REQUIRED")
            self.assertEqual(claim(self.store, form_review_id)["id"], form_review_id)
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == form_review_id,
                ).values(state="COMPLETED"))
            for op_id in app_browser_ids:
                claimed = claim(self.store, op_id)
                self.assertEqual(claimed["id"], op_id)
                self.assertEqual(claimed["attempt_count"], 1)
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(
                        m.operations.c.id == op_id,
                    ).values(state="COMPLETED"))

    def test_application_browser_malformed_opt_in_fails_closed_for_its_kinds_only(self):
        dry_run_id = enqueue_operation(
            self.store, "APPLICATION_DRY_RUN", "fixture", {}, task_key="app-malformed-dry-run",
        )
        apply_mock_id = enqueue_operation(
            self.store, "APPLY_MOCK", "fixture", {}, task_key="app-malformed-apply-mock",
        )
        form_review_id = enqueue_operation(
            self.store, "APPLICATION_FORM_REVIEW", "fixture", {}, task_key="app-malformed-form-review",
        )
        prepare_id = enqueue_operation(
            self.store, "PREPARE", "fixture", {}, task_key="app-malformed-prepare",
        )
        scheduled_browser_id = self.enqueue(
            self.browser_source_id, scheduler="source-policy-v1", task_key="app-malformed-browser",
        )
        malformed_inputs = (
            " ",
            '{"enabled":true,"time_zone":"Private/Value","start_local":"22:00","end_local":"07:00"}',
        )
        for malformed in malformed_inputs:
            with self.subTest(malformed=malformed), \
                    patch.dict(os.environ, {APPLICATION_BROWSER_CONFIG_ENV: malformed}), \
                    patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
                self.assertTrue(is_application_browser_quiet())
                self.assertFalse(is_quiet())
                self.assertFalse(is_document_quiet())
                with self.store.engine.connect() as connection:
                    self.assertCountEqual(
                        [row["id"] for row in _pending_operations(connection)],
                        [form_review_id, prepare_id, scheduled_browser_id],
                    )
                self.assertIsNone(claim(self.store, dry_run_id))
                self.assertIsNone(claim(self.store, apply_mock_id))
        with patch.dict(os.environ, {APPLICATION_BROWSER_CONFIG_ENV: malformed_inputs[1]}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
            self.assertEqual(claim(self.store, form_review_id)["id"], form_review_id)
            self.assertEqual(claim(self.store, prepare_id)["id"], prepare_id)
            self.assertEqual(claim(self.store, scheduled_browser_id)["id"], scheduled_browser_id)

    def test_high_cpu_quiet_hours_is_opt_in_and_kind_scoped(self):
        target_kinds = sorted(HIGH_CPU_KINDS)
        non_target_queued = [
            "DISCOVER",
            "COMPANY_DISCOVER",
            "COMPANY_SOURCE_REFRESH",
            "BROWSER_COLLECTION_DIAGNOSTIC",
            "APPLICATION_DRY_RUN",
            "APPLICATION_FORM_REVIEW",
        ]
        non_target_inline = [
            "AI_EVALUATE",
            "RESUME_EXTRACT",
            "UPLOADED_RESUME_COMPARE",
            "MANUAL_AUTH",
        ]
        target_rows = [{"kind": kind} for kind in target_kinds]
        non_target_rows = [{"kind": kind} for kind in non_target_queued + non_target_inline]

        # Unset, explicit Compose-style empty, and explicitly disabled keep the
        # declared kinds eligible; they also do not affect the other policies.
        for environment in (
            {},
            {HIGH_CPU_CONFIG_ENV: ""},
            {HIGH_CPU_CONFIG_ENV: '{"enabled":false}'},
        ):
            with self.subTest(environment=environment), patch.dict(os.environ):
                os.environ.pop(HIGH_CPU_CONFIG_ENV, None)
                os.environ.update(environment)
                with patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
                    self.assertFalse(is_high_cpu_quiet())
                    for row in target_rows:
                        self.assertFalse(should_defer_high_cpu(row))

        # Inside the configured window only the declared compute-bound kinds are
        # deferred; manual, HTTP-only, browser and discovery paths are untouched.
        for instant in (_QUIET_START, _QUIET_MIDDLE):
            with patch.dict(os.environ, {HIGH_CPU_CONFIG_ENV: _WINDOW}), \
                    patch("workers.browser_quiet_hours._utc_now", return_value=instant):
                self.assertTrue(is_high_cpu_quiet())
                self.assertFalse(is_document_quiet())
                self.assertFalse(is_quiet())
                self.assertFalse(is_application_browser_quiet())
                for row in target_rows:
                    self.assertTrue(should_defer_high_cpu(row), row["kind"])
                for row in non_target_rows:
                    self.assertFalse(should_defer_high_cpu(row), row["kind"])

        # The exclusive end instant resumes work.
        with patch.dict(os.environ, {HIGH_CPU_CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_END):
            self.assertFalse(is_high_cpu_quiet())
            for row in target_rows:
                self.assertFalse(should_defer_high_cpu(row))

        # The document policy stays independent: enabling it does not enable the
        # high-CPU class, and enabling high-CPU does not enable the document policy.
        with patch.dict(os.environ, {DOCUMENT_CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
            self.assertTrue(is_document_quiet())
            self.assertFalse(is_high_cpu_quiet())
        with patch.dict(os.environ, {HIGH_CPU_CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
            self.assertTrue(is_high_cpu_quiet())
            self.assertFalse(is_document_quiet())

        # The SQL clause selects exactly the declared class from persisted rows.
        queued_ids = {}
        for kind in target_kinds + non_target_queued:
            queued_ids[kind] = enqueue_operation(
                self.store, kind, "fixture", {}, task_key=f"high-cpu-clause-{kind.lower()}",
            )
        with self.store.engine.connect() as connection:
            selected = {
                row["kind"] for row in connection.execute(
                    select(m.operations.c.kind).where(high_cpu_clause()),
                ).mappings()
            }
        self.assertEqual(selected, set(target_kinds))

    def test_high_cpu_malformed_opt_in_fails_closed_for_target_kinds_only(self):
        target_rows = [{"kind": kind} for kind in sorted(HIGH_CPU_KINDS)]
        safe_rows = [
            {"kind": kind} for kind in (
                "DISCOVER",
                "MANUAL_AUTH",
                "APPLICATION_FORM_REVIEW",
                "APPLICATION_DRY_RUN",
            )
        ]
        malformed_inputs = (
            " ",
            '{"enabled":true,"time_zone":"Private/Value","start_local":"22:00","end_local":"07:00"}',
        )
        for malformed in malformed_inputs:
            with self.subTest(malformed=malformed), \
                    patch.dict(os.environ, {HIGH_CPU_CONFIG_ENV: malformed}), \
                    patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START):
                self.assertTrue(is_high_cpu_quiet())
                for row in target_rows:
                    self.assertTrue(should_defer_high_cpu(row), row["kind"])
                for row in safe_rows:
                    self.assertFalse(should_defer_high_cpu(row), row["kind"])

    def test_high_cpu_quiet_hours_follows_iana_dst_boundary(self):
        # America/Chicago springs forward at 2027-03-14 02:00 CST (08:00Z):
        # 01:59 local jumps to 03:00 local. The 22:00-07:00 window remains
        # quiet across the skipped hour and ends exactly at 07:00 CDT (12:00Z).
        instants = (
            (datetime(2027, 3, 14, 4, 0, tzinfo=timezone.utc), True),    # 22:00 CST start
            (datetime(2027, 3, 14, 7, 30, tzinfo=timezone.utc), True),    # 01:30 CST
            (datetime(2027, 3, 14, 8, 30, tzinfo=timezone.utc), True),    # 03:30 CDT
            (datetime(2027, 3, 14, 11, 59, tzinfo=timezone.utc), True),   # 06:59 CDT
            (datetime(2027, 3, 14, 12, 0, tzinfo=timezone.utc), False),   # 07:00 CDT end
            (datetime(2027, 3, 14, 15, 0, tzinfo=timezone.utc), False),   # 10:00 CDT
        )
        with patch.dict(os.environ, {HIGH_CPU_CONFIG_ENV: _CHICAGO_WINDOW}):
            for instant, expected in instants:
                with self.subTest(instant=instant):
                    self.assertEqual(is_high_cpu_quiet(at=instant), expected)

    def test_high_cpu_quiet_hours_defers_dispatch_and_claim_without_state_change(self):
        target_ids = {
            kind: enqueue_operation(
                self.store, kind, "fixture", {}, task_key=f"high-cpu-run-{kind.lower()}",
            )
            for kind in sorted(HIGH_CPU_KINDS)
        }
        cancel_id = enqueue_operation(
            self.store, "PREPARE", "fixture", {}, task_key="high-cpu-cancelled",
        )
        terminal_id = enqueue_operation(
            self.store, "AI_EVALUATE_QUEUED", "fixture", {}, task_key="high-cpu-terminal",
        )
        scheduled_browser_id = self.enqueue(
            self.browser_source_id, scheduler="source-policy-v1",
            task_key="high-cpu-scheduled-browser",
        )
        manual_discover_id = self.enqueue(
            self.browser_source_id, task_key="high-cpu-manual-discover",
        )
        company_id = enqueue_operation(
            self.store, "COMPANY_DISCOVER", "company-high-cpu", {},
            task_key="high-cpu-company",
        )
        form_review_id = enqueue_operation(
            self.store, "APPLICATION_FORM_REVIEW", "fixture", {},
            task_key="high-cpu-form-review",
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == cancel_id,
            ).values(cancel_requested=True))
            connection.execute(update(m.operations).where(
                m.operations.c.id == terminal_id,
            ).values(state="COMPLETED", attempt_count=1, completed_at=_QUIET_START.isoformat()))
        initial_rows = {
            op_id: self.operation(op_id) for op_id in (*target_ids.values(), cancel_id)
        }
        controls = [scheduled_browser_id, manual_discover_id, company_id, form_review_id]

        def pending_ids(instant):
            with self.store.engine.connect() as connection:
                return {row["id"] for row in _pending_operations(connection)}

        # Unset, Compose-style empty, and explicitly disabled keep the class eligible.
        for environment in (
            {},
            {HIGH_CPU_CONFIG_ENV: ""},
            {HIGH_CPU_CONFIG_ENV: '{"enabled":false}'},
        ):
            with self.subTest(environment=environment), patch.dict(os.environ):
                os.environ.pop(HIGH_CPU_CONFIG_ENV, None)
                os.environ.update(environment)
                with patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START), \
                        patch("workers.dispatch.now", return_value=_QUIET_START.isoformat()), \
                        patch("workers.operations.now", return_value=_QUIET_START.isoformat()):
                    pending = pending_ids(_QUIET_START)
                    self.assertTrue(set(target_ids.values()) <= pending)
                    self.assertTrue(set(controls) <= pending)

        # Inside the window the class is neither dispatched nor claimed, while
        # browser discovery, HTTP-only and manual controls remain available.
        for instant in (_QUIET_START, _QUIET_MIDDLE):
            with patch.dict(os.environ, {HIGH_CPU_CONFIG_ENV: _WINDOW}), \
                    patch("workers.browser_quiet_hours._utc_now", return_value=instant), \
                    patch("workers.dispatch.now", return_value=instant.isoformat()), \
                    patch("workers.operations.now", return_value=instant.isoformat()):
                pending = pending_ids(instant)
                self.assertFalse(set(target_ids.values()) & pending)
                self.assertTrue(set(controls) <= pending)
                for op_id in target_ids.values():
                    self.assertIsNone(claim(self.store, op_id))

        # Deferral consumed no attempt, lease, due time, timestamp or cancellation.
        for op_id, before in initial_rows.items():
            after = self.operation(op_id)
            self.assertEqual(after["state"], "QUEUED")
            self.assertEqual(after["attempt_count"], 0)
            self.assertIsNone(after["last_attempt_at"])
            self.assertIsNone(after["lease_expires_at"])
            self.assertIsNone(after["next_attempt_at"])
            self.assertEqual(after["updated_at"], before["updated_at"])
        # A cancelled operation is never revived; terminal work is never redispatched.
        with patch.dict(os.environ, {HIGH_CPU_CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_MIDDLE), \
                patch("workers.operations.now", return_value=_QUIET_MIDDLE.isoformat()):
            self.assertIsNone(claim(self.store, cancel_id))
            self.assertIsNone(claim(self.store, terminal_id))
            self.assertNotIn(terminal_id, pending_ids(_QUIET_MIDDLE))
            self.assertIsNone(claim(self.store, cancel_id))

        # At the exclusive end the class resumes once and controls stay eligible.
        with patch.dict(os.environ, {HIGH_CPU_CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_END), \
                patch("workers.dispatch.now", return_value=_QUIET_END.isoformat()), \
                patch("workers.operations.now", return_value=_QUIET_END.isoformat()):
            pending = pending_ids(_QUIET_END)
            self.assertTrue(set(target_ids.values()) <= pending)
            claimed = claim(self.store, company_id)
            self.assertEqual(claimed["id"], company_id)
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == company_id,
                ).values(state="COMPLETED"))
            for op_id in target_ids.values():
                claimed = claim(self.store, op_id)
                self.assertEqual(claimed["id"], op_id)
                self.assertEqual(claimed["attempt_count"], 1)
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(
                        m.operations.c.id == op_id,
                    ).values(state="COMPLETED"))

    def test_high_cpu_quiet_hours_preserves_future_due_time_and_replays(self):
        due_in_quiet = _QUIET_START + timedelta(minutes=30)
        due_after_quiet = _QUIET_END + timedelta(minutes=30)
        in_quiet_id = enqueue_operation(
            self.store, "PREPARE", "fixture", {}, task_key="high-cpu-due-in-quiet",
        )
        after_quiet_id = enqueue_operation(
            self.store, "AI_EVALUATE_QUEUED", "fixture", {}, task_key="high-cpu-due-after-quiet",
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == in_quiet_id,
            ).values(next_attempt_at=due_in_quiet.isoformat()))
            connection.execute(update(m.operations).where(
                m.operations.c.id == after_quiet_id,
            ).values(next_attempt_at=due_after_quiet.isoformat()))

        with patch.dict(os.environ, {HIGH_CPU_CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=due_in_quiet), \
                patch("workers.dispatch.now", return_value=due_in_quiet.isoformat()), \
                patch("workers.operations.now", return_value=due_in_quiet.isoformat()):
            with self.store.engine.connect() as connection:
                self.assertEqual(_pending_operations(connection), [])
            self.assertIsNone(claim(self.store, in_quiet_id))
            self.assertEqual(
                self.operation(in_quiet_id)["next_attempt_at"], due_in_quiet.isoformat(),
            )
            self.assertEqual(self.operation(in_quiet_id)["attempt_count"], 0)

        with patch.dict(os.environ, {HIGH_CPU_CONFIG_ENV: _WINDOW}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_END), \
                patch("workers.dispatch.now", return_value=_QUIET_END.isoformat()), \
                patch("workers.operations.now", return_value=_QUIET_END.isoformat()):
            with self.store.engine.connect() as connection:
                self.assertEqual(
                    [row["id"] for row in _pending_operations(connection)], [in_quiet_id],
                )
            claimed = claim(self.store, in_quiet_id)
            self.assertEqual(claimed["id"], in_quiet_id)
            self.assertEqual(
                self.operation(after_quiet_id)["next_attempt_at"],
                due_after_quiet.isoformat(),
            )

    def test_high_cpu_malformed_policy_defers_only_target_kinds_in_dispatch_and_claim(self):
        target_id = enqueue_operation(
            self.store, "AI_EVALUATE_QUEUED", "fixture", {}, task_key="high-cpu-malformed-ai",
        )
        manual_discover_id = self.enqueue(
            self.browser_source_id, task_key="high-cpu-malformed-manual",
        )
        form_review_id = enqueue_operation(
            self.store, "APPLICATION_FORM_REVIEW", "fixture", {},
            task_key="high-cpu-malformed-form",
        )
        with patch.dict(os.environ, {HIGH_CPU_CONFIG_ENV: " "}), \
                patch("workers.browser_quiet_hours._utc_now", return_value=_QUIET_START), \
                patch("workers.dispatch.now", return_value=_QUIET_START.isoformat()), \
                patch("workers.operations.now", return_value=_QUIET_START.isoformat()):
            with self.store.engine.connect() as connection:
                pending = {row["id"] for row in _pending_operations(connection)}
            self.assertNotIn(target_id, pending)
            self.assertIn(manual_discover_id, pending)
            self.assertIn(form_review_id, pending)
            self.assertIsNone(claim(self.store, target_id))
            self.assertEqual(claim(self.store, manual_discover_id)["id"], manual_discover_id)
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == manual_discover_id,
                ).values(state="COMPLETED"))
            self.assertEqual(claim(self.store, form_review_id)["id"], form_review_id)

    def test_compose_interpolates_quiet_hours_with_expected_unset_semantics(self):
        compose = yaml.safe_load(Path("compose.yml").read_text(encoding="utf-8"))
        environment = compose["x-runtime"]["environment"]
        # Browser collection keeps its protected pass-through: unset stays absent
        # and an explicit empty value is forwarded to fail closed.
        self.assertIsNone(environment["MJOBS_BROWSER_COLLECTION_QUIET_HOURS"])
        for name in (
            "MJOBS_DOCUMENT_WORKER_QUIET_HOURS",
            "MJOBS_APPLICATION_BROWSER_QUIET_HOURS",
            "MJOBS_HIGH_CPU_QUIET_HOURS",
        ):
            self.assertEqual(environment[name], "${%s:-}" % name)
        for service in ("worker", "source-worker", "ai-worker", "document-worker", "scheduler"):
            self.assertEqual(
                compose["services"][service]["environment"]["MJOBS_HIGH_CPU_QUIET_HOURS"],
                "${MJOBS_HIGH_CPU_QUIET_HOURS:-}",
            )


if __name__ == "__main__":
    unittest.main()
