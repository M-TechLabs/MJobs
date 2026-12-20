"""PostgreSQL coverage for cross-profile shared-sheet serialization (#392)."""
from concurrent.futures import ThreadPoolExecutor
import os
import time
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from fixtures.postgres_ci_template import disposable_url
from packages.persistence.store import Store
from services.sheets_tracker_sync import (
    SheetsTrackerSyncError,
    execute_sheets_tracker_sync,
    plan_sheets_tracker_sync,
    save_sheets_tracker_target,
)
from tests.integration.test_sheets_tracker_api_392 import (
    OTHER_PROFILE,
    PROFILE,
    FakeAppendOnlyTransport,
    insert_application,
)


POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")


@unittest.skipUnless(POSTGRES_URL, "NOT_RUN: disposable PostgreSQL URL absent")
class SheetsTrackerSharedLockPostgreSQLTests(unittest.TestCase):
    def setUp(self):
        self.base_url = disposable_url(POSTGRES_URL)
        self.schema = "mjobs_sheets_392_" + uuid4().hex
        self.admin = create_engine(self.base_url, hide_parameters=True)
        self.addCleanup(self.cleanup_schema)
        with self.admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.database_url = self._scoped_url("sheets-392-setup")
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.database_url}):
            command.upgrade(Config("alembic.ini"), "head")
        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile(dict(OTHER_PROFILE))
        insert_application(self.store, suffix="first", company="First Co")
        insert_application(self.store, "other-profile", suffix="second", company="Second Co")
        for profile_id in ("fixture", "other-profile"):
            save_sheets_tracker_target(self.store, profile_id, {
                "enabled": True, "spreadsheet_id": "shared-sheet", "sheet_name": "Tracker",
            })

    def cleanup_schema(self):
        try:
            if (not self.schema.startswith("mjobs_sheets_392_")
                    or len(self.schema) != len("mjobs_sheets_392_") + 32):
                raise ValueError("Unexpected PostgreSQL fixture schema")
            with self.admin.begin() as connection:
                connection.execute(text(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE'))
        finally:
            self.admin.dispose()

    def _scoped_url(self, application_name):
        return self.base_url.update_query_dict({
            "options": f"-csearch_path={self.schema} -clock_timeout=10000 -cstatement_timeout=30000",
            "application_name": application_name,
        }).render_as_string(hide_password=False)

    def test_shared_sheet_lock_across_profiles_and_store_instances(self):
        headers = ["Company", "Title", "Application URL", "Status", "Created At", "Submitted At"]
        first_plan = plan_sheets_tracker_sync(self.store, "fixture", headers, [])
        second_plan = plan_sheets_tracker_sync(self.store, "other-profile", headers, [])
        first_append_entered = threading.Event()
        release_first_append = threading.Event()

        class BlockingTransport(FakeAppendOnlyTransport):
            def append_rows(self, rows):
                first_append_entered.set()
                if not release_first_append.wait(10):
                    raise RuntimeError("test append release timed out")
                return super().append_rows(rows)

        transport = BlockingTransport(headers=headers)
        other_deployment = Store(self._scoped_url("sheets-392-other-deployment"))
        self.addCleanup(other_deployment.engine.dispose)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(
                execute_sheets_tracker_sync, self.store, "fixture", transport,
                confirmed=True, expected_plan_sha256=first_plan["plan_sha256"],
            )
            self.assertTrue(first_append_entered.wait(5))
            second = pool.submit(
                execute_sheets_tracker_sync, other_deployment, "other-profile", transport,
                confirmed=True, expected_plan_sha256=second_plan["plan_sha256"],
            )
            deadline = time.monotonic() + 3
            observed_lock_wait = False
            while time.monotonic() < deadline:
                with self.admin.connect() as connection:
                    wait_type = connection.execute(text(
                        "SELECT wait_event_type FROM pg_stat_activity "
                        "WHERE application_name = :application_name AND state = 'active' "
                    ), {"application_name": "sheets-392-other-deployment"}).scalar_one_or_none()
                if wait_type == "Lock":
                    observed_lock_wait = True
                    break
                time.sleep(0.01)
            release_first_append.set()
            self.assertTrue(observed_lock_wait, "second deployment did not wait on shared-sheet lock")
            self.assertEqual(first.result(timeout=10)["appended_row_count"], 1)
            with self.assertRaises(SheetsTrackerSyncError) as error:
                second.result(timeout=10)
        self.assertEqual(error.exception.code, "PLAN_STALE")
        self.assertEqual(len(transport.append_calls), 1)
        self.assertEqual(transport.rows[0][:2], ["First Co", "Analyst"])
