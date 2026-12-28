"""Existing bootstrap oracles on real isolated PostgreSQL, controlled HTTP only.

Set MJOBS_TEST_POSTGRES_URL to an explicitly disposable loopback mjobs_test*
database. Each fixture owns one Alembic-migrated schema. The collection and
worker assertions are inherited unchanged; only the SQLite lock probe has a
PostgreSQL equivalent. Worker tests require the actual product dispatcher.
No RQ server, public provider request or full journey is exercised here.
"""
import json
import os
import select as socket_select
import socket
import threading
import time
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text

from fixtures.postgres_ci_template import (
    OwnedDatabaseTemplate,
    disposable_url,
    require_template_inputs,
    verify_template,
)
from packages.persistence import models as m
from packages.persistence.bounds import (
    DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS,
    DATABASE_LOCK_TIMEOUT_MS,
    DATABASE_STATEMENT_TIMEOUT_MS,
)
from packages.persistence.store import Store
from services.discovery.sources.collect import configure_source
from tests.integration import test_aggregator_bootstrap_collection as collection
from tests.integration import test_aggregator_bootstrap_worker as worker
from tests.integration.test_remotive import RAW_REMOTIVE_PAYLOAD
from tests.integration.test_spine import PROFILE

_template_pool = None
# Validate before unittest's URL-dependent class skips can hide an opt-in error.
if os.environ.get('MJOBS_CI_POSTGRES_TEMPLATE') == '1':
    require_template_inputs(os.environ)


def setUpModule():
    global _template_pool
    if os.environ.get('MJOBS_CI_POSTGRES_TEMPLATE') != '1':
        return
    require_template_inputs(os.environ)
    pool = OwnedDatabaseTemplate(os.environ['MJOBS_TEST_POSTGRES_URL'])
    report = Path('outputs/ci/postgres-template-proof.json')
    report.unlink(missing_ok=True)
    try:
        started = time.perf_counter()
        pool.start()
        initialization_seconds = time.perf_counter() - started
        proof = verify_template(pool, os.environ['MJOBS_CI_POSTGRES_DUMP_CONTAINER'])
        proof['template_initialization_seconds'] = round(initialization_seconds, 3)
        proof['total_proof_setup_seconds'] = round(time.perf_counter() - started, 3)
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps(proof, indent=2) + '\n', encoding='utf-8')
        print('CI PostgreSQL template proof: ' + json.dumps(proof, sort_keys=True), flush=True)
    except BaseException:
        pool.close()
        raise
    _template_pool = pool


def tearDownModule():
    global _template_pool
    if _template_pool is not None:
        try:
            _template_pool.close()
        finally:
            _template_pool = None


class _PostgresCollectionFixture(unittest.TestCase):
    """Setup-only replacement for worker tests' nested collection fixtures."""
    collect = collection.AggregatorBootstrapCollectionTests.collect
    pending = collection.AggregatorBootstrapCollectionTests.pending
    parent_operation = collection.AggregatorBootstrapCollectionTests.parent_operation
    _activate_v2 = collection.AggregatorBootstrapCollectionTests._activate_v2

    def setUp(self):
        url = disposable_url(os.environ['MJOBS_TEST_POSTGRES_URL'])
        if _template_pool is not None:
            database, self.url = _template_pool.clone()
            self.addCleanup(_template_pool.drop, database)
        else:
            self._schema = 'aggregator_bootstrap_' + uuid4().hex
            self._admin = create_engine(url, connect_args={'connect_timeout': 5}, hide_parameters=True)
            self.addCleanup(self._admin.dispose)
            with self._admin.begin() as connection:
                connection.execute(text('CREATE SCHEMA "' + self._schema + '"'))
            self.addCleanup(self._drop_owned_schema)
            self.url = url.update_query_dict({'options': '-csearch_path=' + self._schema
                + ' -clock_timeout=5000 -cstatement_timeout=30000'}).render_as_string(hide_password=False)
            with patch.dict(os.environ, {'MJOBS_DATABASE_URL': self.url}):
                command.upgrade(Config('alembic.ini'), 'head')
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.assertEqual(self.store.engine.dialect.name, 'postgresql')
        self.store.bind_workspace_mode('FIXTURE')
        self.store.save_profile(deepcopy(PROFILE))
        self.source_id = configure_source(self.store, 'default', provider='remotive')
        self.rows = [deepcopy(RAW_REMOTIVE_PAYLOAD['jobs'][0])]
        self.http_requests = []
        self.after_feed_read = None

    def _drop_owned_schema(self):
        suffix = self._schema.removeprefix('aggregator_bootstrap_')
        if (not self._schema.startswith('aggregator_bootstrap_') or len(suffix) != 32
                or any(char not in '0123456789abcdef' for char in suffix)):
            raise ValueError('Unexpected disposable bootstrap schema')
        with self._admin.begin() as connection:
            connection.execute(text('DROP SCHEMA "' + self._schema + '" CASCADE'))


@unittest.skipUnless(os.environ.get('MJOBS_TEST_POSTGRES_URL'), 'disposable PostgreSQL not configured')
class AggregatorBootstrapCollectionPostgresTests(collection.AggregatorBootstrapCollectionTests):
    setUp = _PostgresCollectionFixture.setUp
    _drop_owned_schema = _PostgresCollectionFixture._drop_owned_schema

    def test_positive_native_hint_parsing_can_lock_source_before_staging(self):
        from services.company_discovery.aggregator_bootstrap import (
            extract_bootstrap_hint,
        )
        self._activate_v2()
        lineage = self.parent_operation()
        self.rows[0]['description'] += '<a href="https://job-boards.greenhouse.io/acme/jobs/1001">Apply</a>'
        def probe(raw, normalized):
            with self.store.engine.begin() as connection:
                self.assertEqual(connection.execute(select(m.job_sources.c.id).where(
                    m.job_sources.c.id == self.source_id).with_for_update(nowait=True)).scalar_one(), self.source_id)
            return extract_bootstrap_hint(raw, normalized)
        with patch('services.company_discovery.aggregator_bootstrap.extract_bootstrap_hint', side_effect=probe) as extract:
            self.assertEqual(self.collect(**lineage)['jobs_seen'], 1)
        extract.assert_called_once()
        self.assertEqual(len(self.pending()), 1)

    def test_pure_hint_parsing_does_not_hold_the_database_write_lock(self):
        def probe(_raw, _normalized):
            # A distinct connection must be able to lock the exact source row
            # without waiting while pure hint parsing runs outside ingestion.
            with self.store.engine.begin() as connection:
                self.assertEqual(connection.execute(select(m.job_sources.c.id).where(
                    m.job_sources.c.id == self.source_id).with_for_update(nowait=True)).scalar_one(), self.source_id)
        with patch('services.company_discovery.aggregator_bootstrap.extract_bootstrap_hint', side_effect=probe) as extract:
            self.assertEqual(self.collect()['jobs_seen'], 1)
        extract.assert_called_once()
        self.assertEqual(self.pending(), [])


@unittest.skipUnless(os.environ.get('MJOBS_TEST_POSTGRES_URL'), 'disposable PostgreSQL not configured')
class AggregatorBootstrapWorkerPostgresTests(worker.AggregatorBootstrapWorkerTests):
    def setUp(self):
        # Existing worker tests create additional collection fixtures inside
        # several test methods. Redirect only that test factory, not Store,
        # production dispatch, authorization, leases, or ingestion behavior.
        factory = patch.object(collection, 'AggregatorBootstrapCollectionTests', _PostgresCollectionFixture)
        factory.start()
        self.addCleanup(factory.stop)
        super().setUp()
        self.assertEqual(self.case.store.engine.dialect.name, 'postgresql')


@unittest.skipUnless(os.environ.get('MJOBS_TEST_POSTGRES_URL'), 'disposable PostgreSQL not configured')
class PostgresSessionTimeoutCapTests(unittest.TestCase):
    """Real PostgreSQL regression for finite session timeout defaults and caps."""

    SETTINGS = (
        'statement_timeout',
        'lock_timeout',
        'idle_in_transaction_session_timeout',
    )
    DEFAULTS = (
        DATABASE_STATEMENT_TIMEOUT_MS,
        DATABASE_LOCK_TIMEOUT_MS,
        DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS,
    )

    def _read_timeouts(self, statement_ms, lock_ms, idle_ms):
        base = disposable_url(os.environ['MJOBS_TEST_POSTGRES_URL'])
        options = (
            f'-cstatement_timeout={statement_ms} -clock_timeout={lock_ms} '
            f'-cidle_in_transaction_session_timeout={idle_ms}'
        )
        url = base.update_query_dict({'options': options}).render_as_string(hide_password=False)
        store = Store(url)
        self.addCleanup(store.engine.dispose)
        with store.engine.connect() as connection:
            rows = connection.execute(text(
                "SELECT name, setting::bigint, unit FROM pg_settings WHERE name IN ("
                "'statement_timeout', 'lock_timeout', 'idle_in_transaction_session_timeout')"
            )).mappings().all()
        settings = {row['name']: (row['setting'], row['unit']) for row in rows}
        for name in self.SETTINGS:
            self.assertEqual(settings[name][1], 'ms')
        return tuple(settings[name][0] for name in self.SETTINGS)

    def test_session_timeout_caps_zero_tighter_equal_and_looser(self):
        defaults = self.DEFAULTS
        cases = (
            ('zero_unlimited', (0, 0, 0), defaults),
            ('tighter', (5000, 5000, 15000), (5000, 5000, 15000)),
            ('equal', defaults, defaults),
            ('looser', (120000, 20000, 300000), defaults),
        )
        for label, configured, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(self._read_timeouts(*configured), expected)


@unittest.skipUnless(os.environ.get('MJOBS_TEST_POSTGRES_URL'), 'disposable PostgreSQL not configured')
class PostgresColdTimeoutRecoveryTests(unittest.TestCase):
    def test_cold_connection_timeout_discards_late_connection_and_recovers(self):
        from packages.persistence import bounds

        target = disposable_url(os.environ['MJOBS_TEST_POSTGRES_URL'])
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(('127.0.0.1', 0))
        listener.listen(4)
        listener.settimeout(.1)
        stop, release, entered, late_closed = (threading.Event() for _ in range(4))
        threads = []

        def tunnel(client, first):
            upstream = None
            try:
                if first:
                    entered.set()
                    if not release.wait(8):
                        return
                upstream = socket.create_connection((target.host, target.port), timeout=3)
                upstream.setblocking(False)
                client.setblocking(False)
                while not stop.is_set():
                    ready, _, _ = socket_select.select([client, upstream], [], [], .1)
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            if first:
                                late_closed.set()
                            return
                        (upstream if source is client else client).sendall(data)
            except (OSError, ValueError):
                pass
            finally:
                client.close()
                if upstream is not None:
                    upstream.close()

        def accept():
            first = True
            while not stop.is_set():
                try:
                    client, _ = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                thread = threading.Thread(target=tunnel, args=(client, first), daemon=True)
                threads.append(thread)
                thread.start()
                first = False

        server = threading.Thread(target=accept, daemon=True)
        server.start()
        url = target.set(host='127.0.0.1', port=listener.getsockname()[1]).render_as_string(hide_password=False)
        store = Store(url)
        driver_connect = store.engine.dialect.dbapi.connect
        calls_lock = threading.Lock()
        calls = []
        late_connection = []

        def observed_connect(*args, **kwargs):
            with calls_lock:
                first = not calls
                calls.append(True)
            connection = driver_connect(*args, **kwargs)
            if first:
                late_connection.append(connection)
            return connection

        try:
            with patch.object(bounds, 'DATABASE_CONNECT_TIMEOUT_SECONDS', .5), \
                    patch.object(store.engine.dialect.dbapi, 'connect', side_effect=observed_connect):
                started = time.monotonic()
                with self.assertRaisesRegex(bounds.DatabaseOperationTimeout, 'DATABASE_CONNECT_TIMEOUT'):
                    with store.engine.connect():
                        self.fail('stalled cold checkout yielded a connection')
                self.assertLess(time.monotonic() - started, 2)
                self.assertTrue(entered.is_set())
                self.assertFalse(late_closed.is_set())
                with store.engine.connect() as connection:
                    self.assertEqual(connection.exec_driver_sql('select 1').scalar_one(), 1)
                release.set()
                self.assertTrue(late_closed.wait(5), 'late PostgreSQL connection was not closed')
                self.assertEqual(len(late_connection), 1, 'stalled driver connection did not complete')
                self.assertTrue(late_connection[0].closed, 'late driver connection remained open')
                with store.engine.connect() as connection:
                    self.assertEqual(connection.exec_driver_sql('select 1').scalar_one(), 1)
        finally:
            release.set()
            stop.set()
            listener.close()
            store.engine.dispose()
            server.join(2)
            for thread in threads:
                thread.join(2)
            self.assertFalse(server.is_alive(), 'fixture listener did not stop')
            self.assertFalse(any(thread.is_alive() for thread in threads), 'fixture tunnel did not stop')
