"""Actual row-lock and two-worker proof on an isolated disposable PostgreSQL schema."""
from concurrent.futures import ThreadPoolExecutor
import os
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, event, select, text

from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import attempt_history
from services.applications.external_capture import capture_external_application
from tests.integration import test_route_attempt_concurrency as contract
from tests.integration.test_lever_form_review_flow import _disposable_postgres_url

POSTGRES_URL = os.environ.get('MJOBS_TEST_POSTGRES_URL')


@unittest.skipUnless(POSTGRES_URL, 'Requires disposable loopback MJOBS_TEST_POSTGRES_URL')
class RouteAttemptPostgreSQLTests(unittest.TestCase):
    def setUp(self):
        url = _disposable_postgres_url(POSTGRES_URL)
        self.schema = 'mjobs_route_attempt_' + uuid4().hex
        self.admin = create_engine(url)
        with self.admin.begin() as connection:
            connection.execute(text('CREATE SCHEMA "' + self.schema + '"'))
        self.addCleanup(self.cleanup_schema)
        database_url = url.update_query_dict({'options': '-csearch_path=' + self.schema +
            ' -clock_timeout=5000 -cstatement_timeout=30000'}).render_as_string(hide_password=False)
        class TestStore(Store):
            def __init__(self, ignored):
                super().__init__(database_url)
            def migrate(self):
                from packages.persistence import resume_workspace  # noqa: F401
                m.metadata.create_all(self.engine)
        store_patch = patch.object(contract, 'Store', TestStore)
        store_patch.start()
        self.addCleanup(store_patch.stop)
        self.case = contract.RouteAttemptConcurrencyTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.url = database_url

    def cleanup_schema(self):
        with self.admin.begin() as connection:
            connection.execute(text('DROP SCHEMA "' + self.schema + '" CASCADE'))
        self.admin.dispose()

    def test_parallel_reservation_and_restart(self):
        self.case.test_independent_connections_race_and_restart_cannot_steal_route()

    def test_two_real_workers_submit_once_and_reviewed_retry(self):
        self.case.test_two_real_workers_only_one_submits_then_explicit_retry_is_safe()

    def test_independent_routes_and_unknown_legacy_owner(self):
        self.case.test_other_routes_remain_available_and_unknown_legacy_owner_fails_closed()

    def test_completed_replay_while_other_application_owns_route(self):
        self.case.test_completed_replay_does_not_reacquire_route_held_by_another_application()

    def test_receipt_recovery_and_ambiguous_owner(self):
        self.case.test_receipt_recovery_releases_only_proven_fenced_confirmed_owner()

    def _capture_and_reservation_race(self, app, *, pause_reservation):
        case = self.case
        store = case.store
        with store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == app["route_id"])).mappings().one())
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == app["job_id"])).mappings().one())
            company = dict(connection.execute(select(m.companies).where(
                m.companies.c.id == job["company_id"])).mappings().one())
        submitted = {
            "profile_id": app["profile_id"],
            "request_id": "pg-external-capture-lock-order-" + uuid4().hex,
            "company": company["name"], "title": job["title"],
            "source": "MANUAL", "applied_at": "2026-01-01T10:00:00Z",
            "application_url": route["url"], "job_description": None,
        }
        def profile_lock(statement):
            return "FROM career_profiles" in statement and "FOR UPDATE" in statement

        def capture_main_profile_lock(statement):
            return (profile_lock(statement)
                    and "career_profiles.name" in statement)

        def application_lock(statement):
            return "FROM applications" in statement and "FOR UPDATE" in statement

        reserve_store = Store(case.url)
        capture_store = Store(case.url)
        listeners = []
        if pause_reservation:
            reservation_holds_profile = threading.Event()
            capture_ready = threading.Event()
            capture_attempted_first_lock = threading.Event()
            capture_first_lock_kind = []
            capture_holds_application = threading.Event()
            capture_main_started = [False]

            @event.listens_for(capture_store.engine, "before_cursor_execute")
            def capture_main_first_lock(connection, cursor, statement, *args):
                if capture_main_started[0]:
                    return
                if not (capture_main_profile_lock(statement)
                        or application_lock(statement)):
                    return
                capture_main_started[0] = True
                capture_ready.set()
                if not reservation_holds_profile.wait(timeout=10):
                    raise AssertionError(
                        "Reservation did not acquire the profile lock")
                capture_first_lock_kind.append(
                    "application" if application_lock(statement) else "profile")
                capture_attempted_first_lock.set()
            listeners.append(
                (capture_store.engine, "before_cursor_execute",
                 capture_main_first_lock))

            @event.listens_for(capture_store.engine, "after_cursor_execute")
            def capture_acquired_application(connection, cursor, statement, *args):
                if application_lock(statement):
                    capture_holds_application.set()
            listeners.append(
                (capture_store.engine, "after_cursor_execute",
                 capture_acquired_application))

            @event.listens_for(reserve_store.engine, "after_cursor_execute")
            def hold_reservation(connection, cursor, statement, *args):
                if profile_lock(statement) and not reservation_holds_profile.is_set():
                    reservation_holds_profile.set()
                    if not capture_ready.wait(timeout=10):
                        raise AssertionError(
                            "External capture did not reach its main transaction")
                    if not capture_attempted_first_lock.wait(timeout=10):
                        raise AssertionError(
                            "External capture did not attempt its first lock")
                    if capture_first_lock_kind[0] == "application":
                        if not capture_holds_application.wait(timeout=10):
                            raise AssertionError(
                                "External capture did not acquire the application lock")
            listeners.append(
                (reserve_store.engine, "after_cursor_execute", hold_reservation))
        else:
            capture_holds_profile = threading.Event()
            reservation_attempted_profile = threading.Event()

            @event.listens_for(capture_store.engine, "after_cursor_execute")
            def hold_capture(connection, cursor, statement, *args):
                if (capture_main_profile_lock(statement)
                        and not capture_holds_profile.is_set()):
                    capture_holds_profile.set()
                    if not reservation_attempted_profile.wait(timeout=10):
                        raise AssertionError(
                            "Reservation did not reach the profile lock")
            listeners.append(
                (capture_store.engine, "after_cursor_execute", hold_capture))

            @event.listens_for(reserve_store.engine, "before_cursor_execute")
            def signal_reservation_profile(connection, cursor, statement, *args):
                if profile_lock(statement):
                    reservation_attempted_profile.set()
            listeners.append(
                (reserve_store.engine, "before_cursor_execute",
                 signal_reservation_profile))

        def reserve():
            current = reserve_store.application(app["id"])
            with reserve_store.engine.connect() as connection:
                live_route = dict(connection.execute(select(m.routes).where(
                    m.routes.c.id == current["route_id"])).mappings().one())
                documents = list(connection.execute(select(m.documents).where(
                    m.documents.c.application_id == current["id"],
                    m.documents.c.version == current["document_version"],
                )).mappings())
            return attempt_history.start_attempt(
                reserve_store, current, live_route, documents,
                request_id="pg-lock-order-" + uuid4().hex,
            )

        def capture():
            return capture_external_application(capture_store, dict(submitted))

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                if pause_reservation:
                    captured = pool.submit(capture)
                    self.assertTrue(
                        capture_ready.wait(timeout=10),
                        "External capture did not reach its main transaction",
                    )
                    reserved = pool.submit(reserve)
                else:
                    captured = pool.submit(capture)
                    self.assertTrue(
                        capture_holds_profile.wait(timeout=10),
                        "External capture did not acquire the profile lock",
                    )
                    reserved = pool.submit(reserve)
                reservation_result = reserved.result(timeout=20)
                capture_result = captured.result(timeout=20)
        finally:
            for engine, name, listener in listeners:
                event.remove(engine, name, listener)
            reserve_store.engine.dispose()
            capture_store.engine.dispose()

        return reservation_result, capture_result

    def test_external_capture_and_reservation_overlap_without_deadlock(self):
        # Scenario 1 catches external capture taking application -> profile;
        # scenario 2 catches reservation taking application -> profile.
        for app_id, pause_reservation in (
                (self.case.app_ids[0], True),
                (self.case.app_ids[1], False)):
            app = self.case.store.application(app_id)
            reservation_result, capture_result = self._capture_and_reservation_race(
                app, pause_reservation=pause_reservation)
            self.assertFalse(reservation_result["replayed"])
            self.assertEqual(capture_result["application_id"], app["id"])
