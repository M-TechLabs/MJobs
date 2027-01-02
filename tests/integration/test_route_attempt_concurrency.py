"""Shared-route ownership across independent applications and worker stores."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text, update
from sqlalchemy.engine import make_url

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import attempt_history as history
from services.applications.rehearsal_store import RehearsalStoreError
from services.applications.run_requests import queue_mock_run
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from workers.operations import OperationControlUnavailable, recover_expired
from workers.tasks import execute_operation
from tests.integration.verified_company_fixture import verify_discovered_jobs


def _retry_transient_control_read(original, *, peer_exited, budget=5.0, interval=0.05):
    """Retry a transient test-child control read without changing production fail-closed behavior."""
    def read(store, operation_id):
        deadline = time.monotonic() + budget
        retried_after_peer_exit = False
        while True:
            try:
                return original(store, operation_id)
            except OperationControlUnavailable:
                if time.monotonic() >= deadline:
                    raise
                if peer_exited():
                    if retried_after_peer_exit:
                        raise
                    # One immediate retry still tolerates a lock released as the peer exited.
                    retried_after_peer_exit = True
                    continue
                time.sleep(interval)
    return read


class RouteAttemptConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mjobs-route-owner-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.url = f'sqlite:///{(self.root / "fixture.db").as_posix()}'
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode('FIXTURE')
        self.receipts = self.root / 'receipts.json'
        server = fixture_server(self.receipts)
        self.origin = server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        self.app_ids = []
        for profile_id in ('fixture', 'fixture-other'):
            profile = deepcopy(PROFILE)
            profile['id'] = profile_id
            self.store.save_profile(profile)
            discover(self.store, self.origin, profile_id)
        # Verify once after all discovery: verification rewrites posting sources,
        # which a later discovery of the same fixture would reject.
        verify_discovered_jobs(self.store)
        for profile_id in ('fixture', 'fixture-other'):
            self.app_ids.append(prepare(self.store, self.store.jobs(profile_id)[0]['id'],
                                        profile_id, self.root))
            record_mock_slot_reviews(self.store, self.app_ids[-1], self.origin)
        self.assertEqual(*(self.store.application(i)['route_id'] for i in self.app_ids))


    def reserve(self, index, request, store=None):
        store = store or self.store
        app = store.application(self.app_ids[index])
        with store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == app['route_id'])).mappings().one())
            docs = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == app['id'],
                m.documents.c.version == app['document_version'])).mappings())
        return history.start_attempt(store, app, route, docs, request_id=request)

    def test_independent_connections_race_and_restart_cannot_steal_route(self):
        barrier = threading.Barrier(2)
        def compete(index):
            store = Store(self.url)
            try:
                barrier.wait(timeout=10)
                try:
                    return index, self.reserve(index, 'parallel', store)['id']
                except history.AttemptConflict as error:
                    return index, error.code
            finally:
                store.engine.dispose()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(compete, (0, 1)))
        self.assertEqual(sum(value == 'APPLICATION_ROUTE_IN_PROGRESS' for _, value in results), 1)
        winner, attempt = next((i, value) for i, value in results if len(value) == 32)
        loser = 1 - winner
        self.assertEqual(self.store.count('application_attempts'), 1)
        restarted = Store(self.url)
        try:
            with self.assertRaisesRegex(history.AttemptConflict, 'APPLICATION_ROUTE_IN_PROGRESS'):
                self.reserve(loser, 'after-restart', restarted)
            # Mutable application metadata cannot release the original route.
            with self.store.engine.begin() as connection:
                other_route = connection.execute(select(m.routes.c.id).where(
                    m.routes.c.id != self.store.application(self.app_ids[winner])['route_id'])).scalar()
                self.assertIsNotNone(other_route)
                connection.execute(update(m.applications).where(
                    m.applications.c.id == self.app_ids[winner]).values(route_id=other_route))
            with self.assertRaisesRegex(history.AttemptConflict, 'APPLICATION_ROUTE_IN_PROGRESS'):
                self.reserve(loser, 'after-route-edit', restarted)
            history.finish_attempt(self.store, attempt, self.store.application(self.app_ids[winner]),
                                   error=RuntimeError('Synthetic stopped browser'))
            self.assertFalse(self.reserve(loser, 'new-reviewed-intent', restarted)['replayed'])
        finally:
            restarted.engine.dispose()

    def test_two_real_workers_only_one_submits_then_explicit_retry_is_safe(self):
        operations = [queue_mock_run(self.store, self.store.application(i)['profile_id'], i,
                      submit=True, request_id='explicit-submit')['operation_id'] for i in self.app_ids]
        env = {'MJOBS_DATABASE_URL': self.url, 'MJOBS_OUTPUT_DIR': str(self.root),
               'MJOBS_MOCK_ORIGIN': self.origin, 'MJOBS_OPERATION_MODE': 'FIXTURE',
               'MJOBS_APPLICATION_AUTOMATION_CONCURRENCY': '2'}
        gate = self.root / 'worker-race'
        gate.mkdir()
        code = '''import json,sys,time
from pathlib import Path
from services.applications import attempt_history as history
from tests.integration.test_route_attempt_concurrency import _retry_transient_control_read
import workers.operations as operations
from workers.tasks import execute_operation
operation_id=sys.argv[1]; gate=Path(sys.argv[2]); original=history.start_attempt
(gate/(operation_id+'.started')).write_text('ready')
def peer_exited():
    return any(path.stem!=operation_id for path in gate.glob('*.exited'))
def wait_for(predicate):
    deadline=time.monotonic()+30
    while not predicate():
        if peer_exited(): raise AssertionError('Peer worker exited before route race completed')
        if time.monotonic()>deadline: raise AssertionError('Route race synchronization failed')
        time.sleep(0.02)
operations._read_operation_control=_retry_transient_control_read(
    operations._read_operation_control, peer_exited=peer_exited)
def race(*args, **kwargs):
    (gate/(operation_id+'.arrived')).write_text('ready')
    wait_for(lambda:len(list(gate.glob('*.arrived')))==2)
    try: result=original(*args, **kwargs)
    except history.AttemptConflict:
        (gate/'blocked').write_text('blocked')
        raise
    wait_for(lambda:(gate/'blocked').exists())
    return result
history.start_attempt=race
try:
    print(json.dumps(execute_operation(operation_id)))
finally:
    (gate/(operation_id+'.exited')).write_text('exited')
'''
        def run_child(operation):
            result = subprocess.run([sys.executable, '-c', code, operation, str(gate)],
                cwd=Path(__file__).resolve().parents[2], env={**os.environ, **env},
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            self.assertEqual(result.returncode, 0, result.stderr[-2000:])
            return json.loads(result.stdout.strip().splitlines()[-1])
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(run_child, operations))
        self.assertEqual(sorted(r['status'] for r in outcomes), ['BLOCKED', 'COMPLETED'],
                         msg=[{'status': result.get('status'),
                               'error_category': result.get('error_category')}
                              for result in outcomes])
        with self.store.engine.connect() as connection:
            rows = list(connection.execute(select(m.operations).where(
                m.operations.c.id.in_(operations))).mappings())
        self.assertEqual(sorted(r['state'] for r in rows), ['BLOCKED', 'COMPLETED'])
        blocked = next(r for r in rows if r['state'] == 'BLOCKED')
        self.assertEqual(blocked['error'], 'APPLICATION_ROUTE_IN_PROGRESS')
        receipts = json.loads(self.receipts.read_text())
        self.assertEqual(len(receipts), 1)
        self.assertEqual(self.store.count('application_attempts'), 1)
        self.assertNotIn(blocked['entity_id'], receipts)
        self.assertEqual(httpx.get(self.origin + '/_test/request-counts', trust_env=False).json()['submit'], 1)
        with patch.dict(os.environ, env):
            self.assertEqual(execute_operation(blocked['id'])['status'], 'ALREADY_CLAIMED_OR_CAPACITY')
            app = self.store.application(blocked['entity_id'])
            retry = queue_mock_run(self.store, app['profile_id'], app['id'], submit=True,
                                   request_id='reviewed-after-other-worker')['operation_id']
            execute_operation(retry)
        self.assertEqual(self.store.application(app['id'])['state'], 'CONFIRMED')
        self.assertEqual(len(json.loads(self.receipts.read_text())), 2)
        self.assertEqual(httpx.get(self.origin + '/_test/request-counts', trust_env=False).json()['submit'], 2)

    def test_child_control_read_retry_recovers_from_transient_unavailability(self):
        operation = queue_mock_run(self.store, self.store.application(self.app_ids[0])['profile_id'],
                                   self.app_ids[0], submit=True,
                                   request_id='forced-control-read-retry')['operation_id']
        env = {'MJOBS_DATABASE_URL': self.url, 'MJOBS_OUTPUT_DIR': str(self.root),
               'MJOBS_MOCK_ORIGIN': self.origin, 'MJOBS_OPERATION_MODE': 'FIXTURE',
               'MJOBS_APPLICATION_AUTOMATION_CONCURRENCY': '2'}
        code = '''import json,sys
from tests.integration.test_route_attempt_concurrency import _retry_transient_control_read
import workers.operations as operations
from workers.tasks import execute_operation
original=operations._read_operation_control
calls=[]
def unavailable_once(store, operation_id):
    calls.append(operation_id)
    if len(calls)==1:
        raise operations.OperationControlUnavailable()
    return original(store, operation_id)
operations._read_operation_control=_retry_transient_control_read(
    unavailable_once, peer_exited=lambda: False, budget=5, interval=0.01)
print(json.dumps({"status": execute_operation(sys.argv[1])["status"], "calls": len(calls)}))
'''
        result = subprocess.run([sys.executable, '-c', code, operation],
            cwd=Path(__file__).resolve().parents[2], env={**os.environ, **env},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        outcome = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(outcome['status'], 'COMPLETED')
        self.assertGreaterEqual(outcome['calls'], 2)
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.operations).where(
                m.operations.c.id == operation)).mappings().one()
        self.assertEqual(row['state'], 'COMPLETED')
        self.assertEqual(len(json.loads(self.receipts.read_text())), 1)
        self.assertEqual(self.store.count('application_attempts'), 1)
        self.assertEqual(self.store.application(self.app_ids[0])['state'], 'CONFIRMED')
        self.assertEqual(httpx.get(self.origin + '/_test/request-counts', trust_env=False).json()['submit'], 1)

    def test_other_routes_remain_available_and_unknown_legacy_owner_fails_closed(self):
        first = self.reserve(0, 'first-route')
        other_job = next(job for job in self.store.jobs('fixture-other')
                         if job['id'] != self.store.application(self.app_ids[1])['job_id'])
        other_app = prepare(self.store, other_job['id'], 'fixture-other', self.root)
        self.app_ids[1] = other_app
        self.assertNotEqual(self.store.application(other_app)['route_id'],
                            self.store.application(self.app_ids[0])['route_id'])
        second = self.reserve(1, 'independent-route')
        history.finish_attempt(self.store, second['id'], self.store.application(other_app),
                               error=RuntimeError('Synthetic browser closed'))
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.delete().where(
                m.audit.c.id == history._event_id(history.STARTED, first['id'])))
        with self.assertRaisesRegex(history.AttemptConflict, 'APPLICATION_ROUTE_REVIEW_REQUIRED'):
            self.reserve(1, 'cannot-infer-legacy-route')

    def test_completed_replay_does_not_reacquire_route_held_by_another_application(self):
        first = self.reserve(0, 'original')
        self.store.transition(self.app_ids[0], ['PREPARED'], 'FILLING')
        self.store.transition(self.app_ids[0], ['FILLING'], 'READY_TO_SUBMIT')
        self.store.transition(self.app_ids[0], ['READY_TO_SUBMIT'], 'DRY_RUN_COMPLETE')
        history.finish_attempt(self.store, first['id'], self.store.application(self.app_ids[0]))
        self.reserve(1, 'other-browser')
        self.assertTrue(self.reserve(0, 'original')['replayed'])
        self.assertEqual(self.store.count('application_attempts'), 2)

    def test_receipt_recovery_releases_only_proven_fenced_confirmed_owner(self):
        app = self.store.application(self.app_ids[0])
        operation = queue_mock_run(self.store, app['profile_id'], app['id'], submit=True,
                                   request_id='crash-after-submit')['operation_id']
        env = {'MJOBS_DATABASE_URL': self.url, 'MJOBS_OUTPUT_DIR': str(self.root),
               'MJOBS_MOCK_ORIGIN': self.origin, 'MJOBS_OPERATION_MODE': 'FIXTURE'}
        # Exit the test-owned worker after provider side effect. SystemExit still
        # runs browser/client cleanup, but suppress the immutable finish receipt to
        # reproduce the durable crash state safely without leaving orphan browsers.
        code = '''import sys
from services.applications import attempt_history, mock_adapter
from workers.tasks import execute_operation
attempt_history.finish_attempt=lambda *args, **kwargs: None
def stopped(*args, **kwargs): raise SystemExit(73)
mock_adapter.record_mock_application_submitted=stopped
execute_operation(sys.argv[1])
'''
        child = subprocess.run([sys.executable, '-c', code, operation],
            cwd=Path(__file__).resolve().parents[2], env={**os.environ, **env},
            capture_output=True, text=True, timeout=90,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.assertEqual(child.returncode, 73, child.stderr[-2000:])
        before = history.read_attempt_history(self.store, app['profile_id'], app['id'])
        self.assertEqual(before['attempts'][0]['state'], 'RUNNING')
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == operation).values(
                lease_expires_at=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()))
        self.assertEqual(recover_expired(self.store), 1)
        with patch.dict(os.environ, env), patch('services.applications.mock_adapter._receipt', return_value=None):
            self.assertEqual(execute_operation(operation)['status'], 'BLOCKED')
        self.assertEqual(self.store.application(app['id'])['state'], 'SUBMISSION_UNCONFIRMED')
        with self.assertRaisesRegex(history.AttemptConflict, 'APPLICATION_ROUTE_IN_PROGRESS'):
            self.reserve(1, 'ambiguous-owner')
        from services.applications.confirmation_recovery import reconcile_confirmation
        result = reconcile_confirmation(self.store, app['profile_id'], app['id'], self.origin,
                                        request_id='explicit-receipt-check', operation_mode='FIXTURE')
        self.assertTrue(result['provider_receipt_verified'])
        # A bare confirmed state is insufficient if the worker fence disappears.
        with self.store.engine.begin() as connection:
            event = dict(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == operation, m.audit.c.action == 'LEASE_RECOVERY')).mappings().one())
            connection.execute(m.audit.delete().where(m.audit.c.id == event['id']))
        with self.assertRaisesRegex(history.AttemptConflict, 'APPLICATION_ROUTE_IN_PROGRESS'):
            self.reserve(1, 'missing-recovery-proof')
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert().values(**event))
        self.assertFalse(self.reserve(1, 'after-verified-recovery')['replayed'])
        self.assertEqual(history.read_attempt_history(self.store, app['profile_id'], app['id']), before)
        self.assertEqual(httpx.get(self.origin+'/_test/request-counts', trust_env=False).json()['submit'], 1)


class PostgresQueueReservationLockOrderTests(unittest.TestCase):
    """Exercise queue, attempt and controls admission on PostgreSQL."""

    def setUp(self):
        url = os.environ.get('MJOBS_SHARED_ADMISSION_POSTGRES_URL')
        if not url:
            self.skipTest('MJOBS_SHARED_ADMISSION_POSTGRES_URL is not configured')
        self.temp = tempfile.TemporaryDirectory(prefix='mjobs-pg-lock-order-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.schema = 'mjobs_lock_order_' + uuid4().hex
        admin_url = make_url(url)
        self.admin = create_engine(admin_url, connect_args={'connect_timeout': 5})
        self.addCleanup(self.admin.dispose)
        with self.admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.addCleanup(self._drop_schema)
        scoped = admin_url.update_query_dict({
            'options': f'-csearch_path={self.schema} -clock_timeout=5000 -cstatement_timeout=30000',
        })
        self.url = scoped.render_as_string(hide_password=False)
        with patch.dict(os.environ, {'MJOBS_DATABASE_URL': self.url}):
            command.upgrade(Config(str(Path(__file__).resolve().parents[2] / 'alembic.ini')), 'head')
        self.profile_id = 'lock-' + uuid4().hex
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode('FIXTURE')
        profile = deepcopy(PROFILE)
        profile['id'] = self.profile_id
        self.store.save_profile(profile)
        server = fixture_server()
        self.origin = server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        discover(self.store, self.origin, self.profile_id)
        verify_discovered_jobs(self.store)
        job = next(row for row in self.store.jobs(self.profile_id)
                   if row['requisition'] == 'B')
        self.app_id = prepare(self.store, job['id'], self.profile_id, self.root)
        record_mock_slot_reviews(self.store, self.app_id, self.origin)

    def _drop_schema(self):
        with self.admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))

    def _reservation(self, store, request_id):
        app = self.store.application(self.app_id)
        with self.store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == app['route_id'])).mappings().one())
            docs = list(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.app_id,
                m.documents.c.version == app['document_version'],
            )).mappings())
        return history.start_attempt(store, app, route, docs, request_id=request_id)

    def test_queue_and_reservation_overlap_completes_without_deadlock(self):
        barrier = threading.Barrier(2)

        def queue():
            owned = Store(self.url)
            try:
                barrier.wait(timeout=5)
                try:
                    return queue_mock_run(
                        owned, self.profile_id, self.app_id, submit=False,
                        request_id='lock-order-overlap',
                    )
                except history.AttemptConflict as error:
                    return error.code
            finally:
                owned.engine.dispose()

        def reserve():
            owned = Store(self.url)
            try:
                barrier.wait(timeout=5)
                try:
                    return self._reservation(owned, 'lock-order-overlap')
                except history.AttemptConflict as error:
                    return error.code
            finally:
                owned.engine.dispose()

        with ThreadPoolExecutor(max_workers=2) as pool:
            queued = pool.submit(queue)
            attempted = pool.submit(reserve)
            results = (queued.result(timeout=15), attempted.result(timeout=15))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertEqual(sum(isinstance(result, str) for result in results), 1)
        self.assertIn(
            next(result for result in results if isinstance(result, str)),
            {'APPLICATION_ATTEMPT_IN_PROGRESS', 'APPLICATION_RUN_IN_PROGRESS'},
        )

    def _overlap_with_public_lock(self, public_request, competing_request):
        competing_store = Store(self.url)
        self.addCleanup(competing_store.engine.dispose)
        public_holds_application = threading.Event()
        competitor_reached_application = threading.Event()

        def application_lock(statement):
            return 'FROM applications' in statement and 'FOR UPDATE' in statement

        @event.listens_for(self.store.engine, 'after_cursor_execute')
        def hold_public_application(connection, cursor, statement, *args):
            if application_lock(statement) and not public_holds_application.is_set():
                public_holds_application.set()
                if not competitor_reached_application.wait(timeout=5):
                    raise AssertionError('Competing request did not reach the application lock')

        @event.listens_for(competing_store.engine, 'before_cursor_execute')
        def signal_competing_application(connection, cursor, statement, *args):
            if application_lock(statement):
                competitor_reached_application.set()

        def compete():
            if not public_holds_application.wait(timeout=5):
                raise AssertionError('Public request did not acquire the application lock')
            try:
                return competing_request(competing_store)
            except (history.AttemptConflict, RehearsalStoreError) as error:
                return error.code

        endpoint = f'/profiles/{self.profile_id}/applications/{self.app_id}'
        app = create_app(self.store, self.origin, self.root, operation_mode='FIXTURE')
        try:
            with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
                competitor = pool.submit(compete)
                response = public_request(client, endpoint)
                result = competitor.result(timeout=15)
        finally:
            event.remove(self.store.engine, 'after_cursor_execute', hold_public_application)
        return response, result

    def test_public_mock_run_pause_check_overlaps_reservation(self):
        response, reservation = self._overlap_with_public_lock(
            lambda client, endpoint: client.post(endpoint + '/mock-run', json={
                'submit': False, 'request_id': 'public-run-overlap',
            }),
            lambda store: self._reservation(store, 'public-reservation-overlap'),
        )
        if isinstance(reservation, dict):
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(response.json()['detail']['code'], 'APPLICATION_ATTEMPT_IN_PROGRESS')
        else:
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(reservation, 'APPLICATION_RUN_IN_PROGRESS')

    def test_public_controls_writer_overlaps_queue(self):
        response, queue = self._overlap_with_public_lock(
            lambda client, endpoint: client.put(endpoint + '/controlled-dry-run/controls', json={
                'paused': True, 'daily_limit': 1, 'request_id': 'public-pause-overlap',
            }),
            lambda store: queue_mock_run(store, self.profile_id, self.app_id,
                                         request_id='controls-queue-overlap'),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['controls']['paused'])
        self.assertEqual(queue, 'APPLICATION_AUTOMATION_PAUSED')


class TransientControlReadRetryTests(unittest.TestCase):
    def test_retries_first_unavailable_control_read_then_returns_delivered_row(self):
        calls = []
        def read(_store, operation_id):
            calls.append(operation_id)
            if len(calls) == 1:
                raise OperationControlUnavailable()
            return ('RUNNING',)
        wrapped = _retry_transient_control_read(
            read, peer_exited=lambda: False, budget=1, interval=0.001)
        self.assertEqual(wrapped(object(), 'owned-operation'), ('RUNNING',))
        self.assertEqual(calls, ['owned-operation', 'owned-operation'])

    def test_peer_exit_stops_retry_without_waiting_for_full_budget(self):
        calls = []
        def read(_store, _operation_id):
            calls.append('unavailable')
            raise OperationControlUnavailable()
        wrapped = _retry_transient_control_read(
            read, peer_exited=lambda: True, budget=30, interval=1)
        started = time.monotonic()
        with self.assertRaises(OperationControlUnavailable):
            wrapped(object(), 'owned-operation')
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(len(calls), 2)
