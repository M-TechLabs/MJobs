"""Opt-in PostgreSQL witness for the MJ-REQ-153 pause/admission fence.

The live case requires an explicitly disposable loopback ``mjobs_test`` URL.
It uses two independent Store engines in a private schema and the real
controlled dry-run pause and admission routes. Offline safety tests run without
opening a connection; the live case is skipped unless explicitly configured.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event
import os
import time
import unittest
from uuid import uuid4

from sqlalchemy import create_engine, event, select, text
from fastapi.testclient import TestClient

from fixtures.postgres_ci_template import disposable_url
from packages.persistence import models as m
from packages.persistence import resume_impact, resume_outcomes, resume_workspace  # noqa: F401
from packages.persistence.store import Store
from tests.integration.test_controlled_application_dry_run import ControlledApplicationDryRunTests
from tests.integration.test_application_pause_resume_154 import ApplicationPauseResume154Tests
from apps.api.main import create_app
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")
CONTROL_ACTION = "CONTROLLED_APPLICATION_CONTROLS_CHANGED"
ADMISSION_ACTION = "CONTROLLED_APPLICATION_ADMITTED"
KIND = "APPLICATION_DRY_RUN"
# Single source for the lock/statement budgets applied to the actor connections.
LOCK_TIMEOUT_MS = 8000
STATEMENT_TIMEOUT_MS = 20000
# The pause writer may legitimately wait up to LOCK_TIMEOUT_MS on the
# application/profile row locks before it writes its control event, so the
# pre-admission wait must exceed that budget rather than undercut it.
PAUSE_CONTROL_MARGIN_S = 5.0
PAUSE_CONTROL_WAIT_S = LOCK_TIMEOUT_MS / 1000 + PAUSE_CONTROL_MARGIN_S


def _write_pause_control(pause_case, application_id):
    """Issue the pause control through the SQLite counterpart's helper.

    ``_set_controls`` is an instance method taking ``(case, application_id)``;
    the bound instance supplies ``case.client``, so the instance is both the
    receiver and the ``case`` argument.
    """
    return pause_case._set_controls(
        pause_case, application_id, request_id="pg-pause-owns-row", paused=True,
    )


class ApplicationPauseResume154PostgresSafetyTests(unittest.TestCase):
    """URL and opt-in gate checks; these tests never connect to PostgreSQL."""

    def test_pause_control_helper_binds_instance_and_case_offline(self):
        class _Response:
            status_code = 200
            text = ""

            @staticmethod
            def json():
                return {"controls": {"paused": True}}

        class _StubClient:
            def __init__(self):
                self.calls = []

            def put(self, path, json):
                self.calls.append((path, json))
                return _Response()

        pause_case = ApplicationPauseResume154Tests(
            "test_mock_run_pause_between_precheck_and_claim_requeues_same_operation",
        )
        pause_case.client = _StubClient()
        _write_pause_control(pause_case, "app-offline")
        self.assertEqual(len(pause_case.client.calls), 1)
        path, body = pause_case.client.calls[0]
        self.assertEqual(
            path,
            "/profiles/fixture/applications/app-offline/controlled-dry-run/controls",
        )
        self.assertEqual(body, {
            "request_id": "pg-pause-owns-row", "paused": True, "daily_limit": 10,
        })

    def test_rejects_non_disposable_postgres_targets(self):
        for value in (
            "sqlite:///fixture.db",
            "postgresql://localhost/mjobs",
            "postgresql://remote.example/mjobs_test",
            "postgresql://localhost/mjobs_test?host=remote.example",
            "postgresql://localhost/mjobs_test?service=production",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                disposable_url(value, env={})

    def test_accepts_only_loopback_mjobs_test_targets(self):
        for host in ("localhost", "127.0.0.1", "[::1]"):
            for database in ("mjobs_test", "mjobs_test_pause_resume"):
                with self.subTest(host=host, database=database):
                    url = disposable_url(f"postgresql://{host}/{database}", env={})
                    self.assertEqual(url.get_backend_name(), "postgresql")
                    self.assertIn(url.host, {"127.0.0.1", "::1"})
                    self.assertEqual(url.database, database)
                    self.assertEqual(url.query.get("hostaddr"), url.host)

    def test_unconfigured_live_case_is_skipped(self):
        self.assertEqual(
            bool(getattr(ApplicationPauseResume154PostgresTests,
                          "__unittest_skip__", False)),
            not bool(POSTGRES_URL),
        )


@unittest.skipUnless(
    POSTGRES_URL,
    "Set MJOBS_TEST_POSTGRES_URL to an explicitly disposable loopback mjobs_test database",
)
class ApplicationPauseResume154PostgresTests(unittest.TestCase):
    """Two Store actors contend on the real controlled-dry-run admission row."""

    def setUp(self):
        base = disposable_url(POSTGRES_URL)
        self.schema = "mjobs_pause154_" + uuid4().hex
        self.schema_created = False
        self.admin = create_engine(base, hide_parameters=True, pool_pre_ping=True)
        self.store_b = None
        self.client_b = None
        self.pause_client = None
        self.fixture = None
        self.store_a = None
        self.pause_case = None
        self.addCleanup(self._cleanup)

        with self.admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.schema_created = True
        scoped_base = base.update_query_dict({
            "options": (
                f"-csearch_path={self.schema} -clock_timeout={LOCK_TIMEOUT_MS} "
                f"-cstatement_timeout={STATEMENT_TIMEOUT_MS}"
            ),
        })
        self.actor_a_name = "mjobs_pause154_a_" + uuid4().hex
        self.actor_b_name = "mjobs_pause154_b_" + uuid4().hex
        actor_a_url = scoped_base.update_query_dict({
            "application_name": self.actor_a_name,
        }).render_as_string(hide_password=False)
        actor_b_url = scoped_base.update_query_dict({
            "application_name": self.actor_b_name,
        }).render_as_string(hide_password=False)

        # Reuse the existing synthetic controlled-dry-run setup. Its discovery
        # server is loopback-only; all persistence for this case is PostgreSQL.
        self.fixture = ControlledApplicationDryRunTests(
            "test_all_providers_review_run_reload_and_replay_without_submission",
        )

        def new_postgres_store():
            self.database_url = actor_a_url
            store = Store(actor_a_url)
            m.metadata.create_all(store.engine)
            return store

        self.fixture._new_store = new_postgres_store
        try:
            self.fixture.setUp()
        except BaseException:
            self._cleanup()
            raise

        self.store_a = self.fixture.store
        self.store_b = Store(actor_b_url)
        self.client_b = TestClient(create_app(
            self.store_b, "http://127.0.0.1:1", self.fixture.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.pause_client = TestClient(create_app(
            self.store_a, "http://127.0.0.1:1", self.fixture.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.pause_case = ApplicationPauseResume154Tests(
            "test_mock_run_pause_between_precheck_and_claim_requeues_same_operation",
        )
        self.pause_case.client = self.pause_client
        self.pause_case.application_id = self.fixture.application_id

    def _cleanup(self):
        for client in (self.client_b, self.pause_client):
            if client is not None:
                client.close()
        if self.fixture is not None:
            fixture_client = getattr(self.fixture, "client", None)
            if fixture_client is not None:
                fixture_client.close()
            fixture_store = getattr(self.fixture, "store", None)
            if fixture_store is not None:
                fixture_store.engine.dispose()
            fixture_temp = getattr(self.fixture, "temp", None)
            if fixture_temp is not None:
                fixture_temp.cleanup()
            self.fixture = None
        if self.store_b is not None:
            self.store_b.engine.dispose()
            self.store_b = None
        try:
            if self.schema_created:
                with self.admin.begin() as connection:
                    connection.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
                self.schema_created = False
        finally:
            self.admin.dispose()

    def _path(self):
        return (f"/profiles/fixture/applications/{self.fixture.application_id}"
                "/controlled-dry-run")

    def _server_lock_wait(self, holder_pid, timeout=6.0):
        deadline = time.monotonic() + timeout
        observed = None
        while time.monotonic() < deadline:
            with self.admin.connect() as connection:
                rows = connection.execute(text(
                    "SELECT pid, wait_event_type, wait_event, "
                    "pg_blocking_pids(pid) AS blockers, query "
                    "FROM pg_stat_activity "
                    "WHERE application_name = :name AND state = 'active'"
                ), {"name": self.actor_b_name}).mappings().all()
            for row in rows:
                observed = dict(row)
                if (row["wait_event_type"] == "Lock"
                        and holder_pid in row["blockers"]
                        and "FOR UPDATE" in row["query"].upper()):
                    return observed
            time.sleep(0.025)
        self.fail(
            "PostgreSQL did not report actor B blocked by pause actor A on "
            f"the application-row FOR UPDATE fence; last observation={observed!r}"
        )

    def _pause_wait_diagnostics(self, pause_future, pause_errors):
        """Describe the pause thread and PostgreSQL lock state after a wait expiry."""
        lines = [
            f"pause_future_done={pause_future.done() if pause_future else None}",
            f"pause_errors={pause_errors!r}",
        ]
        if pause_future is not None and pause_future.done():
            try:
                lines.append(f"pause_result={pause_future.result(timeout=0)!r}")
            except BaseException as error:  # diagnostic only; never masks the failure
                lines.append(f"pause_exception={error!r}")
        try:
            with self.admin.connect() as connection:
                activity = connection.execute(text(
                    "SELECT pid, application_name, state, wait_event_type, wait_event, "
                    "pg_blocking_pids(pid) AS blockers, left(query, 160) AS query "
                    "FROM pg_stat_activity "
                    "WHERE datname = current_database() AND application_name IN "
                    "(:a, :b) ORDER BY application_name"
                ), {"a": self.actor_a_name, "b": self.actor_b_name}).mappings().all()
                locks = connection.execute(text(
                    "SELECT l.pid, l.locktype, l.mode, l.granted, "
                    "c.relname AS relation "
                    "FROM pg_locks l LEFT JOIN pg_class c ON c.oid = l.relation "
                    "WHERE l.pid IN (SELECT pid FROM pg_stat_activity "
                    "WHERE datname = current_database() AND application_name IN "
                    "(:a, :b)) ORDER BY l.pid"
                ), {"a": self.actor_a_name, "b": self.actor_b_name}).mappings().all()
            lines.append(f"pg_stat_activity={[dict(r) for r in activity]!r}")
            lines.append(f"pg_locks={[dict(r) for r in locks]!r}")
        except Exception as error:  # diagnostic only; report the query failure
            lines.append(f"pg diagnostics unavailable: {error!r}")
        return "; ".join(lines)

    def test_committed_pause_wins_over_concurrent_real_admission(self):
        path = self._path()
        preview_response = self.fixture.client.get(path)
        self.assertEqual(preview_response.status_code, 200, preview_response.text)
        preview = preview_response.json()
        self.assertTrue(preview["ready"], preview)
        review = self.fixture.client.post(path + "/reviews", json={
            "request_id": "pg-pause-race-review",
            "fingerprint": preview["fingerprint"],
            "acknowledged": True,
        })
        self.assertEqual(review.status_code, 200, review.text)

        control_inserted = Event()
        commit_pause = Event()
        pause_outcome = []
        pause_errors = []
        admission_outcome = []
        admission_errors = []
        admission_started = Event()

        def after_control_insert(connection, cursor, statement, parameters,
                                 context, executemany):
            compiled = getattr(context, "compiled_parameters", None) or []
            if (f"INSERT INTO {m.audit.name}" in statement
                    and compiled
                    and compiled[0].get("action") == CONTROL_ACTION
                    and compiled[0].get("entity_id") == self.fixture.application_id):
                control_inserted.set()
                if not commit_pause.wait(LOCK_TIMEOUT_MS / 1000):
                    raise TimeoutError("bounded pause transaction release expired")

        def before_admission_fence(connection, cursor, statement, parameters,
                                   context, executemany):
            normalized = " ".join(statement.upper().split())
            if "FROM APPLICATIONS" in normalized and "FOR UPDATE" in normalized:
                admission_started.set()

        event.listen(self.store_a.engine, "after_cursor_execute", after_control_insert)
        event.listen(self.store_b.engine, "before_cursor_execute", before_admission_fence)

        def pause_writer():
            try:
                _write_pause_control(self.pause_case, self.fixture.application_id)
                pause_outcome.append(True)
            except BaseException as error:
                pause_errors.append(error)

        def admission_writer():
            try:
                admission_outcome.append(self.client_b.post(path + "/runs", json={
                    "request_id": "pg-admission-after-pause",
                    "fingerprint": preview["fingerprint"],
                }))
            except BaseException as error:
                admission_errors.append(error)

        pause_pool = ThreadPoolExecutor(max_workers=1)
        admission_pool = ThreadPoolExecutor(max_workers=1)
        pause_future = admission_future = None
        try:
            pause_future = pause_pool.submit(pause_writer)
            # Poll so an exception in the pause thread fails the test at once
            # with its real type and message instead of as a wait timeout.
            deadline = time.monotonic() + PAUSE_CONTROL_WAIT_S
            while not control_inserted.is_set() and not pause_future.done():
                if time.monotonic() >= deadline:
                    break
                control_inserted.wait(0.05)
            if not control_inserted.is_set():
                if pause_errors:
                    error = pause_errors[0]
                    self.fail(
                        "pause thread raised before writing its control event: "
                        f"{type(error).__name__}: {error}; "
                        + self._pause_wait_diagnostics(pause_future, pause_errors)
                    )
                if pause_future.done():
                    self.fail(
                        "pause thread finished without writing its control event; "
                        + self._pause_wait_diagnostics(pause_future, pause_errors)
                    )
                self.fail(
                    "pause API did not write its control event within "
                    f"{PAUSE_CONTROL_WAIT_S:.1f}s (lock_timeout={LOCK_TIMEOUT_MS}ms "
                    f"+ {PAUSE_CONTROL_MARGIN_S:.1f}s margin); "
                    + self._pause_wait_diagnostics(pause_future, pause_errors)
                )
            admission_future = admission_pool.submit(admission_writer)
            self.assertTrue(admission_started.wait(5.0))

            with self.admin.connect() as connection:
                # after_cursor_execute has returned the INSERT result to
                # Python, so actor A can be idle in transaction while its row
                # lock is still held. The unique application_name plus a live
                # transaction identifies that exact pause connection without
                # relying on pg_stat_activity.state = 'active'. Actor B's
                # pg_blocking_pids observation below proves the server lock.
                holder_pid = connection.execute(text(
                    "SELECT pid FROM pg_stat_activity WHERE application_name = :name "
                    "AND xact_start IS NOT NULL"
                ), {"name": self.actor_a_name}).scalar_one()
            self.assertIsInstance(holder_pid, int)
            lock_wait = self._server_lock_wait(holder_pid)
            self.assertNotEqual(lock_wait["pid"], holder_pid)
        finally:
            # The pause transaction can commit only after the independent
            # admission connection was observed waiting on its PostgreSQL row lock.
            commit_pause.set()
            try:
                if pause_future is not None:
                    pause_future.result(timeout=10.0)
            finally:
                try:
                    if admission_future is not None:
                        admission_future.result(timeout=10.0)
                finally:
                    try:
                        event.remove(
                            self.store_a.engine, "after_cursor_execute", after_control_insert,
                        )
                    finally:
                        try:
                            event.remove(
                                self.store_b.engine, "before_cursor_execute",
                                before_admission_fence,
                            )
                        finally:
                            try:
                                pause_pool.shutdown(wait=True, cancel_futures=True)
                            finally:
                                admission_pool.shutdown(wait=True, cancel_futures=True)

        self.assertEqual(pause_errors, [])
        self.assertEqual(admission_errors, [])
        self.assertEqual(len(pause_outcome), 1)
        self.assertIs(pause_outcome[0], True)
        self.assertEqual(len(admission_outcome), 1)
        self.assertEqual(admission_outcome[0].status_code, 409, admission_outcome[0].text)
        self.assertEqual(
            admission_outcome[0].json()["detail"]["code"],
            "CONTROLLED_DRY_RUN_PAUSED",
        )
        persisted_controls = self.client_b.get(path + "/controls")
        self.assertEqual(persisted_controls.status_code, 200, persisted_controls.text)
        self.assertTrue(persisted_controls.json()["paused"])

        with self.store_b.engine.connect() as connection:
            operations = connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == KIND,
                m.operations.c.entity_id == self.fixture.application_id,
            )).all()
            attempts = connection.execute(select(m.attempts.c.id).where(
                m.attempts.c.application_id == self.fixture.application_id,
            )).all()
            admissions = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.fixture.application_id,
                m.audit.c.action == ADMISSION_ACTION,
            )).all()
        self.assertEqual(operations, [])
        self.assertEqual(attempts, [])
        self.assertEqual(admissions, [])


if __name__ == "__main__":
    unittest.main()
