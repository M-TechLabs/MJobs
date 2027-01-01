"""Real owned loopback TLS/HTTP policy controls; no public requests."""
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import sqlite3
import ssl
import threading
import time
import unittest
import warnings
from unittest.mock import patch

from fastapi.testclient import TestClient
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from sqlalchemy import select
from sqlalchemy import exc as sa_exc

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.monitoring import queue_refresh, source_version, schedule_company_sources
from services.company_discovery.monitoring_policy import MonitoringPolicy
from services.company_discovery.public_client import PublicCompanyClient, PublicFetchError
from tests.integration.test_company_monitoring_recovery import MonitoringFixture
from workers import operations
from workers.tasks import execute_operation


_CONTROL_DIAGNOSTIC_CLASSES = (
    sa_exc.DBAPIError, sa_exc.DatabaseError, sa_exc.OperationalError,
    sa_exc.InterfaceError, sa_exc.IntegrityError, sa_exc.InternalError,
    sa_exc.ProgrammingError, sa_exc.NotSupportedError, sa_exc.DataError,
    sa_exc.TimeoutError, sqlite3.Error, sqlite3.DatabaseError,
    sqlite3.OperationalError, sqlite3.InterfaceError, sqlite3.IntegrityError,
    sqlite3.InternalError, sqlite3.ProgrammingError, sqlite3.NotSupportedError,
    sqlite3.DataError,
)


def _control_exception_class(error):
    if error is None:
        return None
    kind = type(error)
    if kind in _CONTROL_DIAGNOSTIC_CLASSES:
        return kind.__module__ + "." + kind.__name__
    return "OTHER"


class _ControlReadDiagnostics:
    """Observe the real reader without changing its result or refusal."""

    def __init__(self, reader):
        self._reader = reader
        self._reader_code = reader.__code__
        self._lock = threading.Lock()
        self._records = []
        self._overflow = 0

    def _reader_line(self, error):
        line = None
        tb = error.__traceback__ if error is not None else None
        for _ in range(64):
            if tb is None:
                break
            if tb.tb_frame.f_code is self._reader_code:
                line = tb.tb_lineno
            tb = tb.tb_next
        return line

    def _metadata(self, failure, elapsed_ms):
        # "from None" suppresses display, but keeps the wrapped exception.
        context = failure.__context__
        original = context.orig if isinstance(context, sa_exc.DBAPIError) else None
        code = getattr(original, "sqlite_errorcode", None) if isinstance(original, sqlite3.Error) else None
        return {
            "exception_class": "workers.operations.OperationControlUnavailable",
            "context_class": _control_exception_class(context),
            "dbapi_class": _control_exception_class(original),
            "sqlite_code": code if type(code) is int and 0 <= code <= 0xFFFF else None,
            "reader_raise_line": self._reader_line(failure),
            "reader_context_line": self._reader_line(context),
            # Includes checkout and cleanup; this is not a SQL-only deadline.
            "reader_elapsed_ms": elapsed_ms,
        }

    def __call__(self, *args, **kwargs):
        started = time.monotonic()
        try:
            return self._reader(*args, **kwargs)
        except operations.OperationControlUnavailable as failure:
            try:
                item = self._metadata(failure, round((time.monotonic() - started) * 1000, 3))
            except Exception:
                item = {"metadata": "UNAVAILABLE"}
            with self._lock:
                if len(self._records) < 8:
                    self._records.append(item)
                else:
                    self._overflow += 1
            raise

    def snapshot(self):
        with self._lock:
            return {"records": [dict(item) for item in self._records], "overflow": self._overflow}


class ControlReadDiagnosticsTests(unittest.TestCase):
    def test_success_delegates_once_and_preserves_result(self):
        calls, argument, returned = [], object(), object()

        def reader(*args, **kwargs):
            calls.append((args, kwargs))
            return returned

        diagnostics = _ControlReadDiagnostics(reader)
        self.assertIs(diagnostics(argument, operation_id="synthetic"), returned)
        self.assertEqual(calls, [((argument,), {"operation_id": "synthetic"})])
        self.assertEqual(diagnostics.snapshot(), {"records": [], "overflow": 0})

    def test_dbapi_refusal_identity_privacy_bound_and_detached_snapshot(self):
        private = "SYNTHETIC_PRIVATE_SQL_PARAMETER_AND_ERROR"
        original = sqlite3.OperationalError(private)
        original.sqlite_errorcode = sqlite3.SQLITE_BUSY
        wrapped = sa_exc.OperationalError("SELECT " + private, {"private": private}, original)
        refusal = operations.OperationControlUnavailable()

        def reader():
            try:
                raise wrapped
            except sa_exc.DBAPIError:
                raise refusal from None

        diagnostics = _ControlReadDiagnostics(reader)
        for _ in range(10):
            with self.assertRaises(operations.OperationControlUnavailable) as raised:
                diagnostics()
            self.assertIs(raised.exception, refusal)
        snapshot = diagnostics.snapshot()
        self.assertEqual(len(snapshot["records"]), 8)
        self.assertEqual(snapshot["overflow"], 2)
        item = snapshot["records"][0]
        self.assertEqual(item["context_class"], "sqlalchemy.exc.OperationalError")
        self.assertEqual(item["dbapi_class"], "sqlite3.OperationalError")
        self.assertEqual(item["sqlite_code"], sqlite3.SQLITE_BUSY)
        self.assertIsInstance(item["reader_raise_line"], int)
        self.assertIsInstance(item["reader_context_line"], int)
        self.assertGreaterEqual(item["reader_elapsed_ms"], 0)
        self.assertNotIn(private, json.dumps(snapshot))
        snapshot["records"][0]["sqlite_code"] = -1
        snapshot["records"].clear()
        self.assertEqual(diagnostics.snapshot()["records"][0]["sqlite_code"], sqlite3.SQLITE_BUSY)

    def test_pool_refusal_is_distinguished_without_exposing_its_message(self):
        private = "SYNTHETIC_PRIVATE_POOL_ERROR"
        refusal = operations.OperationControlUnavailable()

        def reader():
            try:
                raise sa_exc.TimeoutError(private)
            except sa_exc.TimeoutError:
                raise refusal from None

        diagnostics = _ControlReadDiagnostics(reader)
        with self.assertRaises(operations.OperationControlUnavailable) as raised:
            diagnostics()
        self.assertIs(raised.exception, refusal)
        item = diagnostics.snapshot()["records"][0]
        self.assertEqual(item["context_class"], "sqlalchemy.exc.TimeoutError")
        self.assertIsNone(item["sqlite_code"])
        self.assertIsNone(item["dbapi_class"])
        self.assertNotIn(private, json.dumps(item))

    def test_metadata_failure_cannot_replace_original_refusal(self):
        refusal = operations.OperationControlUnavailable()

        def reader():
            raise refusal

        diagnostics = _ControlReadDiagnostics(reader)
        with patch.object(diagnostics, "_metadata", side_effect=RuntimeError("SYNTHETIC_PRIVATE_METADATA")):
            with self.assertRaises(operations.OperationControlUnavailable) as raised:
                diagnostics()
        self.assertIs(raised.exception, refusal)
        self.assertEqual(diagnostics.snapshot(), {"records": [{"metadata": "UNAVAILABLE"}], "overflow": 0})


class CompanyMonitoringPolicyTransportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = MonitoringFixture()
        self.addCleanup(self.fixture.close)
        # This suite measures parallel TLS/rate behavior, so committed control
        # reads must coexist with durable rate-cursor writes. Rollback-journal
        # lock refusal is tested separately; never retry or relax its 100 ms gate.
        # Change only this owned temporary database, not Store or shared fixtures.
        with self.fixture.store.engine.connect() as connection:
            self.assertEqual(
                connection.exec_driver_sql('PRAGMA journal_mode=WAL').scalar_one(),
                'wal')
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'employer.example')])
        stamp = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(stamp-timedelta(minutes=1))
            .not_valid_after(stamp+timedelta(hours=1)).add_extension(
                x509.SubjectAlternativeName([x509.DNSName('employer.example')]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
        certfile = self.fixture.root / 'cert.pem'
        keyfile = self.fixture.root / 'key.pem'
        certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                             serialization.NoEncryption()))
        self.context = ssl.create_default_context()
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context.load_verify_locations(cafile=str(certfile))
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.minimum_version = ssl.TLSVersion.TLSv1_2
        server_context.load_cert_chain(str(certfile), str(keyfile))
        self.starts = []
        self.admitted = []
        self.active = 0
        self.peak = 0
        self.lock = threading.Lock()
        self.release = threading.Event()
        fixture = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass
            def do_GET(self):
                with fixture.lock:
                    fixture.starts.append((self.path, time.monotonic()))
                if self.path == '/stall-header':
                    fixture.release.wait(3)
                    return
                if self.path == '/stall-body':
                    self.send_response(200)
                    self.send_header('Content-Length', '20')
                    self.end_headers()
                    self.wfile.write(b'x')
                    self.wfile.flush()
                    fixture.release.wait(3)
                    return
                if self.path.startswith('/jobs/'):
                    with fixture.lock:
                        fixture.active += 1
                        fixture.peak = max(fixture.peak, fixture.active)
                    try:
                        fixture.release.wait(1.3)
                    finally:
                        with fixture.lock:
                            fixture.active -= 1
                body = fixture.fixture.pages[self.path].encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Content-Type', 'text/html')
                self.end_headers()
                self.wfile.write(body)
        class Server(ThreadingHTTPServer):
            daemon_threads = False
        self.server = Server(('127.0.0.1', 0), Handler)
        self.server.socket = server_context.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())

    def transport(self):
        # Only resolution/trust anchor are fixture seams. HTTPS origin checks,
        # actual sockets/TLS/HTTP parsing, rate, timeout and ownership stay real.
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch.object(PublicCompanyClient, '_resolve',
            return_value=[(socket.AF_INET, self.server.server_address)]))
        stack.enter_context(patch('services.company_discovery.public_client.ssl.create_default_context',
                                 return_value=self.context))
        # Record the instant the client itself admits each request. Server
        # arrival also includes connect/TLS jitter, which is not pacing.
        wait = PublicCompanyClient._wait
        def admit(client, deadline):
            wait(client, deadline)
            self.admitted.append(client._last_request)
        stack.enter_context(patch.object(PublicCompanyClient, '_wait', admit))
        return stack

    def _real_tls_worker_policy_samples(self, rate, expected_peak, *, request_timeout):
        # Each job page is held 1.3 s and one timed-out probe halts sampling, so
        # leave room for slow runners. The 2 s budget has its own stall test.
        # At 15 rpm a timeout above 4 s would also allow a second probe worker.
        rows = [dict(id=str(index), title='Python Engineer', content_text='Python SQL',
                     url=f'https://employer.example/jobs/{index}') for index in range(8)]
        self.fixture.pages['/jobs.json'] = json.dumps(dict(version='https://jsonfeed.org/version/1.1', items=rows))
        for index in range(8):
            self.fixture.pages[f'/jobs/{index}'] = '<html>No structured identity</html>'
        def app(store):
            return create_app(store, 'http://127.0.0.1:1', self.fixture.root,
                              'redis://127.0.0.1:1/0', operation_mode='PERSONAL')
        with TestClient(app(self.fixture.store)) as api:
            response = api.put(f"/company-sources/{self.fixture.source['id']}/monitoring", json=dict(
                source_version=source_version(self.fixture.source), revision=0, poll_interval=300,
                request_timeout=request_timeout, rate_limit=rate, concurrency=2, jitter_seconds=17))
            self.assertEqual(response.status_code, 200, response.text)
            monitor = response.json()
            response = api.post(f"/company-sources/{self.fixture.source['id']}/refresh", json={'profile_id':'fixture'})
            self.assertEqual(response.status_code, 202, response.text)
            operation_id = response.json()['operation_id']
        diagnostics = _ControlReadDiagnostics(operations._read_operation_control)
        with self.transport(), patch.dict(os.environ, self.fixture.env), patch.object(
                operations, '_read_operation_control', new=diagnostics):
            result = execute_operation(operation_id)
            message = result
            if result['status'] != 'COMPLETED':
                message = {'result': result, 'control_read_diagnostics': diagnostics.snapshot()}
            self.assertEqual(result['status'], 'COMPLETED', message)
            count = len(self.starts)
            self.assertEqual(execute_operation(operation_id)['status'], 'ALREADY_CLAIMED_OR_CAPACITY')
            self.assertEqual(len(self.starts), count, 'receipt replay must not fetch')
        self.assertEqual(count, 8, 'robots, career, feed, exactly five samples')
        self.assertEqual(self.peak, expected_peak)
        self.assertEqual(self.active, 0)
        admitted = sorted(self.admitted)
        self.assertEqual(len(admitted), count)
        self.assertTrue(all(b - a >= 60. / rate - .10 for a,b in zip(admitted, admitted[1:])), admitted)
        # No request reaches the server ahead of the pace, counted from the first admission.
        self.assertTrue(all(at - admitted[0] >= index * 60. / rate - .10
                            for index, (_path, at) in enumerate(self.starts)), (admitted, self.starts))
        self.assertFalse(any(thread.name.startswith('mjobs-monitor-link') for thread in threading.enumerate()))
        reopened = Store(self.fixture.store.url)
        try:
            with TestClient(app(reopened)) as api:
                readback = api.get(f'/operations/{operation_id}').json()
                self.assertEqual(readback['state'], 'COMPLETED')
                source = next(row for row in api.get('/company-sources/view').json()['company_sources']
                              if row['id'] == self.fixture.source['id'])
                self.assertEqual(source['monitoring']['status'], 'HEALTHY')
                self.assertEqual(source['monitoring']['concurrency'], 2)
                self.assertEqual(source['monitoring']['rate_limit'], rate)
                self.assertNotIn('request_not_before', source['monitoring'])
            with reopened.engine.connect() as connection:
                saved = connection.execute(select(m.company_source_monitoring)).mappings().one()
                self.assertEqual(saved['completed_operation_id'], operation_id)
                self.assertEqual(saved['status'], 'HEALTHY')
                self.assertEqual(saved['revision'], monitor['revision'])
                self.assertEqual(saved['concurrency'], 2)
                self.assertEqual(connection.execute(select(m.operations.c.state).where(m.operations.c.id == operation_id)).scalar_one(), 'COMPLETED')
                self.assertIsNotNone(saved['request_not_before'])
            self.assertEqual(reopened.count('canonical_jobs'), 8)
            self.assertEqual(reopened.count('source_quality_observations'), 1)
        finally:
            reopened.engine.dispose()

    def test_parallel_fixture_control_reads_preserve_committed_authority(self):
        # A durable rate reservation can overlap another probe's control read.
        # Keep a real SQLite writer open beyond the read's 100 ms lock budget;
        # the positive transport fixture must support independent committed reads.
        self.fixture.configure()
        operation_id = queue_refresh(
            self.fixture.store, self.fixture.source['id'], 'fixture')['operation_id']
        with patch.dict(os.environ, self.fixture.env):
            operation = operations.claim(self.fixture.store, operation_id)
        self.assertIsNotNone(operation)

        with self.fixture.store.engine.begin() as writer:
            writer.exec_driver_sql('BEGIN EXCLUSIVE')
            writer.execute(m.operations.update().where(m.operations.c.id == operation_id)
                           .values(cancel_requested=True))
            operations.check_cancelled(
                self.fixture.store, operation_id, operation['attempt_count'])
            self.assertTrue(writer.connection.driver_connection.in_transaction,
                            'the control read must not end the writer transaction')

        reopened = Store(self.fixture.store.url)
        try:
            with self.assertRaises(operations.OperationCancelled):
                operations.check_cancelled(
                    reopened, operation_id, operation['attempt_count'])
        finally:
            reopened.engine.dispose()

    def test_real_tls_worker_policy_parallel_sampling_receipt_and_fresh_readback(self):
        self._real_tls_worker_policy_samples(60, 2, request_timeout=10)

    def test_real_tls_floor_fifteen_rpm_five_samples_save_receipt(self):
        self._real_tls_worker_policy_samples(15, 1, request_timeout=4)

    def test_actual_tls_header_and_body_stalls_observe_two_second_request_budget(self):
        for path in ('/stall-header', '/stall-body'):
            with self.subTest(path=path):
                client = PublicCompanyClient('https://employer.example', policy=MonitoringPolicy(request_timeout=2))
                try:
                    with self.transport():
                        start = time.monotonic()
                        with self.assertRaisesRegex(PublicFetchError, 'FETCH_DEADLINE'):
                            client._request_once('https://employer.example' + path, time.monotonic() + 10)
                        self.assertLess(time.monotonic() - start, 3)
                    self.assertEqual(client._sockets, set())
                finally:
                    client.close()

    def test_cancel_during_real_tls_handshake_owns_detached_tls_socket(self):
        from workers.operations import OperationCancelled
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        listener.settimeout(3)
        entered, cancelled = threading.Event(), threading.Event()
        peers, errors = [], []
        def serve():
            try:
                peer, _ = listener.accept()
                peers.append(peer)
                with peer:
                    peer.settimeout(60)
                    if peer.recv(4096):
                        entered.set()
                    peer.recv(4096)  # no TLS response; wait for owned client closure
            except OSError:
                pass
        def check():
            if cancelled.is_set():
                raise OperationCancelled()
        client = PublicCompanyClient('https://employer.example', check=check,
                                     policy=MonitoringPolicy(request_timeout=10))
        def request():
            try:
                client._request_once('https://employer.example/jobs', time.monotonic() + 30)
            except BaseException as error:
                errors.append(error)
        server_thread = threading.Thread(target=serve)
        server_thread.start()
        thread = threading.Thread(target=request)
        try:
            with patch.object(client, '_resolve', return_value=[(socket.AF_INET, listener.getsockname())]), patch(
                    'services.company_discovery.public_client.ssl.create_default_context', return_value=self.context):
                thread.start()
                self.assertTrue(entered.wait(10), 'actual TLS ClientHello must precede cancellation')
                start = time.monotonic()
                cancelled.set()
                thread.join(8)
                self.assertFalse(thread.is_alive(), 'handshake must close the owned detached SSLSocket')
                self.assertLess(time.monotonic()-start, 8)
                self.assertIsInstance(errors[0], OperationCancelled)
        finally:
            cancelled.set()
            for peer in peers:
                try:
                    peer.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                peer.close()
            client.close()
            thread.join(3)
            listener.close()
            server_thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertFalse(server_thread.is_alive())
        self.assertEqual(client._sockets, set())

    def test_both_client_paths_enforce_explicit_tls12_floor(self):
        for policy in (None, MonitoringPolicy(request_timeout=2)):
            with self.subTest(policy=policy):
                with warnings.catch_warnings():
                    warnings.simplefilter('ignore', DeprecationWarning)
                    self.context.minimum_version = ssl.TLSVersion.TLSv1
                client = PublicCompanyClient('https://employer.example', policy=policy)
                try:
                    with self.transport():
                        response = client._request_once('https://employer.example/robots.txt', time.monotonic()+5)
                    self.assertEqual(response.status_code, 200)
                    self.assertGreaterEqual(self.context.minimum_version, ssl.TLSVersion.TLSv1_2)
                finally:
                    client.close()

    def _fresh_empty_feed_progress(self, rate):
        self.fixture.pages['/jobs.json'] = json.dumps(dict(version='https://jsonfeed.org/version/1.1', items=[]))
        app = create_app(self.fixture.store, 'http://127.0.0.1:1', self.fixture.root,
                         'redis://127.0.0.1:1/0', operation_mode='PERSONAL')
        with TestClient(app) as api:
            response = api.put(f"/company-sources/{self.fixture.source['id']}/monitoring", json=dict(
                source_version=source_version(self.fixture.source), revision=0, poll_interval=300,
                request_timeout=2, rate_limit=rate))
            self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(self.fixture.monitor()['request_not_before'])
        scheduled = schedule_company_sources(self.fixture.store)['scheduled']
        self.assertEqual(len(scheduled), 1)
        with self.transport(), patch.dict(os.environ, self.fixture.env):
            result = execute_operation(scheduled[0]['operation_id'])
        print('FRESH_EMPTY_FEED', json.dumps(dict(rate=rate, result=result['status'],
            error=result.get('error_category'), paths=[path for path, _ in self.starts],
            monitor_status=self.fixture.monitor()['status'])))
        self.assertEqual(result['status'], 'COMPLETED', result)
        self.assertEqual([path for path, _ in self.starts], ['/robots.txt', '/careers', '/jobs.json'])
        reopened = Store(self.fixture.store.url)
        try:
            fresh = create_app(reopened, 'http://127.0.0.1:1', self.fixture.root,
                               'redis://127.0.0.1:1/0', operation_mode='PERSONAL')
            with TestClient(fresh) as api:
                operation = api.get(f"/operations/{scheduled[0]['operation_id']}").json()
                self.assertEqual(operation['state'], 'COMPLETED')
                source = next(row for row in api.get('/company-sources/view').json()['company_sources']
                              if row['id'] == self.fixture.source['id'])
                self.assertEqual(source['monitoring']['rate_limit'], rate)
                self.assertEqual(source['monitoring']['status'], 'HEALTHY')
            with reopened.engine.connect() as connection:
                self.assertEqual(connection.execute(select(m.company_source_monitoring.c.completed_operation_id)).scalar_one(),
                                 scheduled[0]['operation_id'])
            self.assertEqual(reopened.count('canonical_jobs'), 0)
            self.assertEqual(reopened.count('source_quality_observations'), 1)
        finally:
            reopened.engine.dispose()

    def test_fresh_floor_fifteen_rpm_empty_feed_saves_receipt(self):
        self._fresh_empty_feed_progress(15)

    def test_incompatible_rates_rejected_before_network_or_persistence(self):
        app = create_app(self.fixture.store, 'http://127.0.0.1:1', self.fixture.root,
                         'redis://127.0.0.1:1/0', operation_mode='PERSONAL')
        with TestClient(app) as api:
            for rate in (1, 2, 14):
                with self.subTest(rate=rate):
                    response = api.put(f"/company-sources/{self.fixture.source['id']}/monitoring", json=dict(
                        source_version=source_version(self.fixture.source), revision=0, poll_interval=300,
                        request_timeout=2, rate_limit=rate))
                    self.assertEqual(response.status_code, 422, response.text)
                    # Request validation returns safe structural diagnostics only;
                    # submitted field names and dynamic constraint text are not reflected.
                    self.assertTrue(any(error['loc'] == ['body', '[field]']
                                        and error['type'] == 'greater_than_equal'
                                        and error['msg'] == 'Value too small'
                                        for error in response.json()['detail']))
                    self.assertNotIn('rate_limit', response.text)
        self.assertEqual(self.starts, [])
        self.assertEqual(self.fixture.store.count('company_source_monitoring'), 0)
        self.assertEqual(self.fixture.store.count('worker_operations'), 0)
