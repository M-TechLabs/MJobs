"""Actual fixture profile, private host, retained observer and original admission."""
import ctypes as c
from ctypes import wintypes as w
from hashlib import sha256
import sys
import threading
import time
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import select

from packages.persistence import models as m
from services.applications.browser_tree import BrowserTreeJob
from services.applications.manual_auth_isolated import open_isolated_manual_auth_window
from services.operations.progress import operation_public_record
from tests.integration import test_manual_auth_session as sessions
from workers.operations import admit_inline, OperationConcurrencyLimit


@unittest.skipUnless(sys.platform == 'win32', 'Native isolated Windows host')
class ManualAuthIsolatedBrowserTests(unittest.TestCase):
    setUp = sessions.ManualAuthSessionApiTests.setUp
    tearDown = sessions.ManualAuthSessionApiTests.tearDown
    bound_manual_auth_body = sessions.ManualAuthSessionApiTests.bound_manual_auth_body

    def test_saved_attempt_private_host_observer_closure_and_held_capacity(self):
        self.exercise(mounted=False)

    def test_mounted_api_closes_original_tree_then_allows_separate_explicit_retry(self):
        self.exercise(mounted=True)
        self.exercise(mounted=True)

    def test_native_sign_in_persists_for_separate_worker_dry_run_without_replay(self):
        import json
        import os
        from pathlib import Path
        import subprocess
        from services.applications.attempt_history import read_attempt_history
        from services.applications.browser_profile_metadata import read_browser_profile_metadata
        from services.applications.browser_profiles import browser_profile_path
        from tests.fixtures.manual_auth_isolated_owner import controlled_job
        original = read_attempt_history(self.store, 'fixture', self.application_id)['attempts']
        application_root = self.root / self.application_id
        profile = browser_profile_path(application_root, initialize=False)
        metadata = lambda: read_browser_profile_metadata(
            application_root, profile, provider='mock-ats', site=self.origin)
        before_metadata = metadata()
        self.assertIsNotNone(before_metadata)
        self.assertEqual(before_metadata['status'], 'AUTH_REQUIRED')
        self.assertFalse(before_metadata['likely_authenticated'])
        (self.root / 'close-browser').touch()
        with patch('services.applications.manual_auth_isolated.BrowserTreeJob',
                   controlled_job(self.root, sign_in=True)):
            response = self.client.post(self.url, json=self.bound_manual_auth_body())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.store.application(self.application_id)['state'], 'AUTH_REQUIRED')
        after_host_metadata = metadata()
        self.assertEqual(after_host_metadata['status'], 'AUTHENTICATION_UNKNOWN')
        self.assertIsNone(after_host_metadata['likely_authenticated'])
        self.assertEqual(after_host_metadata['profile_id'], before_metadata['profile_id'])
        self.assertEqual(after_host_metadata['created_at'], before_metadata['created_at'])
        self.assertGreaterEqual(after_host_metadata['last_used'], before_metadata['last_used'])
        self.assertEqual(read_attempt_history(self.store, 'fixture', self.application_id)['attempts'], original)
        self.assertEqual(httpx.get(self.origin + '/_test/request-counts').json(), {'review': 0, 'submit': 0})
        body = {'submit': False, 'request_id': 'native-sign-in-dry-run'}
        endpoint = f'/profiles/fixture/applications/{self.application_id}/mock-run'
        queued = self.client.post(endpoint, json=body)
        self.assertEqual(queued.status_code, 202, queued.text)
        operation = queued.json()['operation_id']
        env = {**os.environ, 'MJOBS_DATABASE_URL': self.store.url,
            'MJOBS_OUTPUT_DIR': str(self.root), 'MJOBS_MOCK_ORIGIN': self.origin,
            'MJOBS_OPERATION_MODE': 'FIXTURE', 'PYTHONUTF8': '1'}
        code = 'import json,sys;from workers.tasks import execute_operation;print(json.dumps(execute_operation(sys.argv[1])))'
        child = subprocess.run([sys.executable, '-c', code, operation],
            cwd=Path(__file__).resolve().parents[2], env=env, capture_output=True, text=True, timeout=90)
        self.assertEqual(child.returncode, 0, child.stderr[-1500:])
        self.assertEqual(json.loads(child.stdout.strip().splitlines()[-1])['status'], 'COMPLETED')
        self.assertEqual(self.store.application(self.application_id)['state'], 'DRY_RUN_COMPLETE')
        after_worker_metadata = metadata()
        self.assertEqual(after_worker_metadata['status'], 'AUTHENTICATION_UNKNOWN')
        self.assertIsNone(after_worker_metadata['likely_authenticated'])
        self.assertEqual(after_worker_metadata['profile_id'], before_metadata['profile_id'])
        self.assertEqual(after_worker_metadata['created_at'], before_metadata['created_at'])
        self.assertGreaterEqual(after_worker_metadata['last_used'], after_host_metadata['last_used'])
        after = read_attempt_history(self.store, 'fixture', self.application_id)['attempts']
        self.assertEqual(len(after), len(original) + 1)
        self.assertTrue(all(attempt in after for attempt in original))
        replay = self.client.post(endpoint, json=body)
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.json()['operation_id'], operation)
        repeated_worker = subprocess.run([sys.executable, '-c', code, operation],
            cwd=Path(__file__).resolve().parents[2], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(repeated_worker.returncode, 0, repeated_worker.stderr[-1500:])
        self.assertEqual(json.loads(repeated_worker.stdout.strip().splitlines()[-1])['status'],
                         'ALREADY_CLAIMED_OR_CAPACITY')
        self.assertEqual(read_attempt_history(self.store, 'fixture', self.application_id)['attempts'], after)
        self.assertEqual(httpx.get(self.origin + '/_test/request-counts').json(), {'review': 1, 'submit': 0})

    def test_mounted_prelaunch_cancellation_confirms_native_rollback_and_releases_capacity(self):
        from services.applications.browser_tree_ipc import BrowserTreeObserver
        from workers.operations import OperationCancelled
        application = self.store.application(self.application_id)
        attempts = self.store.count('application_attempts')
        enrolled = []
        def observer(*args, **kwargs):
            actual = BrowserTreeObserver(*args, **kwargs)
            enrolled.append(actual)
            return actual
        def check(*args):
            if enrolled:
                raise OperationCancelled('synthetic cancellation before launch')
        with patch('services.applications.manual_auth_isolated.BrowserTreeObserver', side_effect=observer), \
                patch('apps.api.manual_auth.check_cancelled', side_effect=check), \
                patch.object(BrowserTreeJob, 'launch') as launch:
            response = self.client.post(self.url, json=self.bound_manual_auth_body())
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('cancelled', response.text)
        launch.assert_not_called()
        self.assertEqual(len(enrolled), 1)
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.operations).where(m.operations.c.kind == 'MANUAL_AUTH')).mappings().one()
            audit = connection.execute(select(m.audit).where(m.audit.c.entity_id == row['id'],
                m.audit.c.action == 'MANUAL_AUTH_TREE_BOOTSTRAP_ROLLED_BACK')).mappings().all()
        self.assertEqual(row['state'], 'CANCELLED')
        self.assertEqual(len(audit), 1)
        self.assertNotIn('tree_retention', row['recovery_metadata']['manual_auth_owner'])
        another = admit_inline(self.store, 'MANUAL_AUTH', 'another-synthetic-app')
        self.assertTrue(another)
        self.assertEqual(self.store.application(self.application_id), application)
        self.assertEqual(self.store.count('application_attempts'), attempts)
        self.assertEqual(httpx.get(self.origin + '/_test/request-counts').json(), {'review': 0, 'submit': 0})

    def exercise(self, *, mounted):
        application = self.store.application(self.application_id)
        attempts = self.store.count('application_attempts')
        with self.store.engine.connect() as connection:
            attempt = connection.execute(select(m.attempts).where(
                m.attempts.c.application_id == self.application_id).order_by(
                    m.attempts.c.started_at.desc(), m.attempts.c.id.desc())).mappings().first()
        token = 'a' * 64
        operation = None if mounted else admit_inline(self.store, 'MANUAL_AUTH', self.application_id,
            owner_token=token, manual_auth_identity={'profile_id': 'fixture', 'attempt_id': attempt['id']})
        job = BrowserTreeJob()
        query = job.query_handle()
        posted = []
        done = threading.Event()
        user = c.WinDLL('user32', use_last_error=True)
        callback_type = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        user.EnumWindows.argtypes = [callback_type, w.LPARAM]
        user.EnumWindows.restype = w.BOOL
        user.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]
        user.GetWindowThreadProcessId.restype = w.DWORD
        user.IsWindowVisible.argtypes = [w.HWND]
        user.IsWindowVisible.restype = w.BOOL
        user.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        user.PostMessageW.restype = w.BOOL

        @callback_type
        def close_owned(hwnd, param):
            pid = w.DWORD()
            user.GetWindowThreadProcessId(hwnd, c.byref(pid))
            if user.IsWindowVisible(hwnd) and query.contains(pid.value) is True:
                if user.PostMessageW(hwnd, 0x10, 0, 0):
                    posted.append(pid.value)
            return True

        def stimulus():
            deadline = time.monotonic() + 20
            while not done.is_set() and time.monotonic() < deadline:
                accounting = query.accounting()
                if accounting and accounting['active'] >= 4:
                    # Delay is a fixture stimulus only. Neither elapsed time nor
                    # the close message certifies production browser closure.
                    if not done.wait(2):
                        user.EnumWindows(close_owned, 0)
                    if posted:
                        return
                done.wait(.05)

        closer = threading.Thread(target=stimulus, daemon=True)
        closer.start()
        try:
            with patch('services.applications.manual_auth_isolated.BrowserTreeJob', return_value=job):
                if mounted:
                    response = self.client.post(self.url, json=self.bound_manual_auth_body())
                    self.assertEqual(response.status_code, 200, response.text)
                    status = response.json()['status']
                    with self.store.engine.connect() as connection:
                        operation = connection.execute(select(m.operations.c.id).where(
                            m.operations.c.kind == 'MANUAL_AUTH').order_by(
                                m.operations.c.started_at.desc(), m.operations.c.id.desc())).scalar()
                else:
                    status = open_isolated_manual_auth_window(store=self.store, operation_id=operation,
                        application_id=self.application_id, attempt_id=attempt['id'],
                        mock_origin=self.origin, output_dir=self.root, owner_token=token, budget_seconds=20)
            self.assertEqual(status, 'MANUAL_AUTH_WINDOW_CLOSED')
            self.assertTrue(posted, 'Owned window close stimulus was not delivered')
            with self.store.engine.connect() as connection:
                row = dict(connection.execute(select(m.operations).where(
                    m.operations.c.id == operation)).mappings().one())
            owner = row['recovery_metadata']['manual_auth_owner']
            certificate = owner['tree_closure']
            self.assertEqual(certificate['binding'], {'operation_id': operation,
                'application_id': self.application_id, 'attempt_id': attempt['id'],
                'profile_id': 'fixture', 'owner_digest': owner['token_sha256'] if mounted
                else sha256(token.encode()).hexdigest()})
            self.assertEqual(certificate['observer'], owner['tree_observer'])
            self.assertGreaterEqual(certificate['accounting']['total'], 4)
            self.assertEqual(certificate['accounting']['active'], 0)
            self.assertEqual(certificate['accounting']['terminated'], 0)
            self.assertEqual(row['state'], 'COMPLETED' if mounted else 'RUNNING')
            self.assertNotIn('tree_closure', str(operation_public_record(row)))
            self.assertEqual(self.store.application(self.application_id), application)
            self.assertEqual(self.store.count('application_attempts'), attempts)
            if not mounted:
                with self.assertRaises(OperationConcurrencyLimit):
                    admit_inline(self.store, 'MANUAL_AUTH', 'another-app')
            self.assertEqual(httpx.get(self.origin + '/_test/request-counts').json(), {'review': 0, 'submit': 0})
        finally:
            done.set()
            closer.join(5)
            query.close()
            job.close()
