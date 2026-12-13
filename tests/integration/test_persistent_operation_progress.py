"""Profile-scoped readback for durable operation progress."""
from copy import deepcopy
import asyncio
import json
from datetime import datetime, timedelta
import os
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import event, select, update
from sqlalchemy.exc import DBAPIError

from apps.api.main import create_app
from apps.api.operation_progress import _read_profile_progress, create_operation_progress_router
from cli.ui_e2e import assert_blocked_mock_operation
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from packages.persistence import models as m
from services.discovery.pipeline import discover
from services.discovery.sources.collect import configure_source
from services.documents.generate import prepare
from services.operations.progress import record_operation_progress, record_running_operation_progress
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation
from workers.operations import check_cancelled, claim
from workers.tasks import execute_operation


class PersistentOperationProgressApiTests(unittest.TestCase):
    def test_legacy_operation_endpoint_matches_onboarding_blocked_mock_contract(self):
        application_id = "synthetic-application"
        operation_id = enqueue_operation(
            self.store, "APPLY_MOCK", application_id, {"submit": False})
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                state="BLOCKED"))

        response = self.client.get(f"/operations/{operation_id}")

        self.assertEqual(response.status_code, 200, response.text)
        record = response.json()
        self.assertEqual(record["kind"], "APPLY_MOCK")
        self.assertEqual(record["entity_id"], application_id)
        self.assertEqual(record["state"], "BLOCKED")
        self.assertNotIn("operation_type", record)
        assert_blocked_mock_operation(record, application_id=application_id)

    def test_profile_progress_exposes_retry_deadline_without_internal_payloads(self):
        identifier = self._operation("fixture", "PRIVATE_OPERATION_PARAMS_SENTINEL")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == identifier).values(
                state="QUEUED", current_step="RETRY_WAIT", next_attempt_at="2026-10-11T12:00:00+00:00"))
        row = self._read("fixture")[0]
        self.assertEqual(row["next_attempt_at"], "2026-10-11T12:00:00+00:00")
        self.assertNotIn("PRIVATE_OPERATION_PARAMS_SENTINEL", str(row))

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-operation-progress-api-")
        self.root = Path(self.directory.name)
        self.database_url = f"sqlite:///{(self.root / 'operations.db').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        other = deepcopy(PROFILE)
        other.update(id="other-profile", name="Other Fixture", email="other@example.test")
        self.store.save_profile(other)
        self.client = self._client()

    def _client(self):
        return TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE"))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def _operation(self, profile_id, marker):
        return enqueue_operation(self.store, "DISCOVER", profile_id, {"request_marker": marker})

    def _read(self, profile_id):
        response = self.client.get(f"/profiles/{profile_id}/operations/progress")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(set(response.json()), {"operations"})
        return response.json()["operations"]

    def test_profile_progress_is_durable_and_exposes_only_the_safe_read_model(self):
        operation_id = self._operation("fixture", "PRIVATE_OPERATION_PARAMS_SENTINEL")
        public_progress = record_operation_progress(
            self.store,
            operation_id,
            current_step="FETCH_SOURCE",
            progress=38,
            state="RUNNING",
            error="PRIVATE_OPERATION_ERROR_SENTINEL",
            retry_count=2,
            recovery_metadata={
                "action": "RETRY",
                "reason_code": "QUEUE_TIMEOUT",
                "retry_after_seconds": 600,
                "retryable": True,
            },
        )
        self.assertEqual(public_progress["progress"], 38)

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.client = self._client()
        operations = self._read("fixture")
        self.assertEqual(len(operations), 1)
        operation = operations[0]
        self.assertEqual(set(operation), {
            "operation_id", "operation_type", "entity_id", "state", "current_step",
            "progress", "started_at", "updated_at", "completed_at", "retry_count",
            "recovery_summary", "next_attempt_at", "error_category",
        })
        self.assertEqual(operation["operation_id"], operation_id)
        self.assertEqual(operation["operation_type"], "DISCOVER")
        self.assertEqual(operation["entity_id"], "fixture")
        self.assertEqual(operation["state"], "RUNNING")
        self.assertEqual(operation["current_step"], "FETCH_SOURCE")
        self.assertEqual(operation["progress"], 38)
        self.assertIsNotNone(operation["updated_at"])
        self.assertIsNone(operation["completed_at"])
        self.assertEqual(operation["retry_count"], 2)
        self.assertEqual(operation["recovery_summary"], "RETRY: QUEUE_TIMEOUT")
        self.assertIsNotNone(operation["started_at"])
        self.assertNotIn("params", operation)
        self.assertNotIn("error", operation)
        self.assertNotIn("recovery_metadata", operation)
        serialized = self.client.get("/profiles/fixture/operations/progress").text
        self.assertNotIn("PRIVATE_OPERATION_PARAMS_SENTINEL", serialized)
        self.assertNotIn("PRIVATE_OPERATION_ERROR_SENTINEL", serialized)

    def test_progress_listing_is_profile_scoped_and_hides_foreign_operations(self):
        fixture_operation = self._operation("fixture", "fixture-only")
        other_operation = self._operation("other-profile", "other-only")

        # Application operations use an application ID as entity_id. Verify the
        # endpoint maps those IDs through the owning profile before returning them.
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            discover(self.store, origin, "other-profile")
        job_id = self.store.jobs("fixture")[0]["id"]
        fixture_application = prepare(self.store, job_id, "fixture", self.root)
        other_application = prepare(self.store, job_id, "other-profile", self.root)
        fixture_application_operation = enqueue_operation(
            self.store, "APPLY_MOCK", fixture_application, {"submit": False})
        other_application_operation = enqueue_operation(
            self.store, "APPLY_MOCK", other_application, {"submit": False})

        fixture_rows = self._read("fixture")
        other_rows = self._read("other-profile")

        fixture_ids = {row["operation_id"] for row in fixture_rows}
        other_ids = {row["operation_id"] for row in other_rows}
        self.assertEqual(fixture_ids, {fixture_operation, fixture_application_operation})
        self.assertEqual(other_ids, {other_operation, other_application_operation})
        self.assertTrue(fixture_ids.isdisjoint(other_ids))

    def test_get_and_stream_share_company_operation_owner_fence(self):
        owned = enqueue_operation(self.store, "COMPANY_SOURCE_REFRESH", "shared-source",
                                  {"profile_ids": ["fixture"]})
        foreign = enqueue_operation(self.store, "COMPANY_SOURCE_REFRESH", "fixture",
                                    {"profile_ids": ["other-profile"]})
        discovery = enqueue_operation(self.store, "COMPANY_DISCOVER", "company-request",
                                      {"profile_id": "fixture"})
        expected = {owned, discovery}
        self.assertEqual({row["operation_id"] for row in self._read("fixture")}, expected)
        self.assertEqual({row["operation_id"] for row in self._read("other-profile")}, {foreign})
        route = next(route for route in create_operation_progress_router(self.store).routes
                     if getattr(route, "path", None) ==
                     "/profiles/{profile_id}/operations/progress/events")
        response = route.endpoint(profile_id="fixture", limit=100,
                                  request=SimpleNamespace(is_disconnected=AsyncMock(return_value=False)))

        async def first_event():
            try:
                return await anext(response.body_iterator)
            finally:
                await response.body_iterator.aclose()

        payload = json.loads(asyncio.run(first_event()).removeprefix("data: ").strip())
        self.assertEqual({row["operation_id"] for row in payload["operations"]}, expected)

    def test_queued_operations_without_progress_return_safe_defaults(self):
        operation_id = self._operation("fixture", "queued-without-progress")

        rows = self._read("fixture")

        operation = next(row for row in rows if row["operation_id"] == operation_id)
        self.assertEqual(operation["state"], "QUEUED")
        self.assertEqual(operation["progress"], 0)
        self.assertIsNone(operation["current_step"])
        self.assertIsNone(operation["started_at"])
        self.assertIsNone(operation["completed_at"])
        self.assertEqual(operation["retry_count"], 0)
        self.assertEqual(operation["recovery_summary"], "")

    def test_invalid_progress_update_is_rejected_without_changing_readback(self):
        operation_id = self._operation("fixture", "invalid-progress")
        record_operation_progress(
            self.store, operation_id, current_step="FETCH_SOURCE", progress=30, state="RUNNING")
        before = next(row for row in self._read("fixture") if row["operation_id"] == operation_id)

        with self.assertRaises(ValueError):
            record_operation_progress(
                self.store, operation_id, current_step="FETCH_SOURCE", progress=101)

        after = next(row for row in self._read("fixture") if row["operation_id"] == operation_id)
        self.assertEqual(after, before)

    def test_unknown_profile_returns_not_found(self):
        response = self.client.get("/profiles/missing-profile/operations/progress")
        self.assertEqual(response.status_code, 404)
        stream_response = self.client.get("/profiles/missing-profile/operations/progress/events")
        self.assertEqual(stream_response.status_code, 404)

    def test_progress_event_stream_starts_with_scoped_safe_snapshot(self):
        operation_id = self._operation("fixture", "PRIVATE_STREAM_PARAMS_SENTINEL")
        self._operation("other-profile", "PRIVATE_FOREIGN_STREAM_SENTINEL")
        record_operation_progress(
            self.store, operation_id, current_step="FETCH_SOURCE", progress=37,
            state="RUNNING", error="PRIVATE_STREAM_ERROR_SENTINEL")
        route = next((route for route in create_operation_progress_router(self.store).routes
                      if getattr(route, "path", None) ==
                      "/profiles/{profile_id}/operations/progress/events"), None)
        self.assertIsNotNone(route, "profile progress SSE route should be registered")
        response = route.endpoint(
            profile_id="fixture",
            request=SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
            limit=100,
        )
        self.assertEqual(response.media_type, "text/event-stream")

        async def first_and_updated_events():
            try:
                first = await anext(response.body_iterator)
                record_operation_progress(
                    self.store, operation_id, current_step="SCORE_MATCHES", progress=72,
                    state="RUNNING")
                second = await asyncio.wait_for(anext(response.body_iterator), timeout=3)
                return first, second
            finally:
                await response.body_iterator.aclose()

        first, second = asyncio.run(first_and_updated_events())
        serialized = first.decode() if isinstance(first, bytes) else first
        updated = second.decode() if isinstance(second, bytes) else second
        self.assertTrue(serialized.startswith("data: "), serialized)
        payload = json.loads(serialized.removeprefix("data: ").strip())
        self.assertEqual(set(payload), {"operations"})
        self.assertEqual([row["operation_id"] for row in payload["operations"]], [operation_id])
        operation = payload["operations"][0]
        self.assertEqual(operation["current_step"], "FETCH_SOURCE")
        self.assertEqual(operation["progress"], 37)
        self.assertNotIn("params", operation)
        self.assertNotIn("error", operation)
        self.assertNotIn("PRIVATE_STREAM_PARAMS_SENTINEL", serialized)
        self.assertNotIn("PRIVATE_FOREIGN_STREAM_SENTINEL", serialized)
        self.assertNotIn("PRIVATE_STREAM_ERROR_SENTINEL", serialized)
        updated_payload = json.loads(updated.removeprefix("data: ").strip())
        self.assertEqual(updated_payload["operations"][0]["current_step"], "SCORE_MATCHES")
        self.assertEqual(updated_payload["operations"][0]["progress"], 72)

    def test_configured_source_worker_progress_is_visible_before_collection(self):
        source_id = configure_source(self.store, "progress-fixture", provider="greenhouse")
        operation_id = enqueue_operation(
            self.store, "DISCOVER", "fixture",
            {"source_id": source_id, "profile_ids": ["fixture"]},
        )
        collector_entered = threading.Event()
        release_collector = threading.Event()
        worker_result = []

        def controlled_collection(*_args, **_kwargs):
            collector_entered.set()
            if not release_collector.wait(10):
                raise AssertionError("fixture collector release timed out")
            return {}

        environment = {
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root / "outputs"),
        }
        worker = threading.Thread(
            target=lambda: worker_result.append(execute_operation(operation_id)),
            name="mjobs-fixture-discovery-progress",
            daemon=True,
        )
        try:
            with patch.dict(os.environ, environment), patch(
                    "workers.tasks.collect_source", side_effect=controlled_collection):
                worker.start()
                self.assertTrue(collector_entered.wait(5), "worker did not enter controlled collector")
                rows = self._read("fixture")
                progress = next(row for row in rows if row["operation_id"] == operation_id)
                self.assertEqual(progress["state"], "RUNNING")
                self.assertEqual(progress["current_step"], "FETCHING_POSTINGS")
                self.assertEqual(progress["progress"], 1)
                self.assertNotIn("source_url", progress)
                self.assertNotIn("params", progress)
        finally:
            release_collector.set()
            worker.join(timeout=10)
        self.assertFalse(worker.is_alive(), "fixture discovery worker did not finish")
        self.assertEqual(worker_result[0]["status"], "COMPLETED")
        terminal = next(row for row in self._read("fixture")
                        if row["operation_id"] == operation_id)
        self.assertEqual(terminal["state"], "COMPLETED")

    def test_worker_progress_rejects_stale_attempt_atomically(self):
        operation_id = self._operation("fixture", "stale-attempt-progress")
        running = claim(self.store, operation_id)
        self.assertIsNotNone(running)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id,
            ).values(attempt_count=running["attempt_count"] + 1))

        self.assertFalse(record_running_operation_progress(
            self.store, operation_id,
            attempt_count=running["attempt_count"],
            current_step="FETCHING_POSTINGS", progress=1,
        ))
        row = next(item for item in self._read("fixture")
                   if item["operation_id"] == operation_id)
        self.assertEqual(row["state"], "RUNNING")
        self.assertEqual(row["current_step"], "PREPARING")
        self.assertEqual(row["progress"], 1)

    def test_contended_optional_progress_does_not_dead_letter_discovery(self):
        source_id = configure_source(self.store, "contended-progress-fixture", provider="greenhouse")
        operation_id = enqueue_operation(
            self.store, "DISCOVER", "fixture",
            {"source_id": source_id, "profile_ids": ["fixture"]},
        )
        collector_entered = threading.Event()
        release_collector = threading.Event()
        worker_result = []

        def controlled_collection(*_args, **_kwargs):
            collector_entered.set()
            if not release_collector.wait(10):
                raise AssertionError("fixture collector release timed out")
            return {}

        environment = {
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root / "outputs"),
        }
        worker = threading.Thread(
            target=lambda: worker_result.append(execute_operation(operation_id)),
            name="mjobs-fixture-discovery-contended-progress",
            daemon=True,
        )
        contention = DBAPIError("UPDATE worker_operations", {}, RuntimeError("synthetic lock timeout"))
        try:
            with patch.dict(os.environ, environment), patch(
                    "workers.tasks.collect_source", side_effect=controlled_collection), patch(
                    "workers.tasks.record_running_operation_progress", side_effect=contention):
                worker.start()
                self.assertTrue(collector_entered.wait(5), "worker did not reach controlled collector")
                progress = next(row for row in self._read("fixture")
                                if row["operation_id"] == operation_id)
                self.assertEqual(progress["state"], "RUNNING")
                self.assertEqual(progress["current_step"], "PREPARING")
        finally:
            release_collector.set()
            worker.join(timeout=10)
        self.assertFalse(worker.is_alive(), "fixture discovery worker did not finish")
        self.assertEqual(worker_result[0]["status"], "COMPLETED")
        terminal = next(row for row in self._read("fixture")
                        if row["operation_id"] == operation_id)
        self.assertEqual(terminal["state"], "COMPLETED")

    def test_declined_older_progress_keeps_current_attempt_authorized(self):
        operation_id = self._operation("fixture", "advanced-progress")
        running = claim(self.store, operation_id)
        self.assertIsNotNone(running)
        self.assertTrue(record_running_operation_progress(
            self.store, operation_id,
            attempt_count=running["attempt_count"],
            current_step="FETCHING_POSTINGS", progress=2,
        ))

        self.assertFalse(record_running_operation_progress(
            self.store, operation_id,
            attempt_count=running["attempt_count"],
            current_step="FETCHING_POSTINGS", progress=1,
        ))
        check_cancelled(self.store, operation_id, running["attempt_count"])
        row = next(item for item in self._read("fixture")
                   if item["operation_id"] == operation_id)
        self.assertEqual(row["current_step"], "FETCHING_POSTINGS")
        self.assertEqual(row["progress"], 2)

    def test_worker_progress_checks_lease_after_row_serialization(self):
        operation_id = self._operation("fixture", "expired-transaction-progress")
        running = claim(self.store, operation_id)
        self.assertIsNotNone(running)
        with self.store.engine.connect() as connection:
            lease = connection.execute(select(m.operations.c.lease_expires_at).where(
                m.operations.c.id == operation_id)).scalar_one()
        transaction_time = (datetime.fromisoformat(lease) + timedelta(seconds=1)).isoformat()
        lock_read_completed = threading.Event()

        def observe_locked_row(_connection, _cursor, statement, _parameters, _context, _many):
            normalized = statement.lower()
            if normalized.lstrip().startswith("select") and "from worker_operations" in normalized:
                lock_read_completed.set()

        def transaction_now():
            self.assertTrue(lock_read_completed.is_set(), "clock sampled before row lock completed")
            return transaction_time

        event.listen(self.store.engine, "after_cursor_execute", observe_locked_row)
        try:
            with patch("services.operations.progress.now", side_effect=transaction_now):
                self.assertFalse(record_running_operation_progress(
                    self.store, operation_id,
                    attempt_count=running["attempt_count"],
                    current_step="FETCHING_POSTINGS", progress=1,
                ))
        finally:
            event.remove(self.store.engine, "after_cursor_execute", observe_locked_row)
        row = next(item for item in self._read("fixture")
                   if item["operation_id"] == operation_id)
        self.assertEqual(row["state"], "RUNNING")
        self.assertEqual(row["current_step"], "PREPARING")

    def test_profile_progress_snapshot_reads_operation_rows_in_one_query(self):
        self._operation("fixture", "first")
        self._operation("fixture", "second")
        statements = []

        def capture(_connection, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)

        event.listen(self.store.engine, "before_cursor_execute", capture)
        try:
            _read_profile_progress(self.store, "fixture", 100)
        finally:
            event.remove(self.store.engine, "before_cursor_execute", capture)

        table = m.operations.name.lower()
        operation_reads = [statement for statement in statements
                           if f"from {table}" in statement.lower()]
        self.assertEqual(len(operation_reads), 1, operation_reads)


if __name__ == "__main__":
    unittest.main()
