"""Source-wide observed counts are durable, qualified, and profile-independent."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, now
from services.discovery.sources.collect import (
    _global_source_snapshot_eligible,
    _monotonic_elapsed_ms,
    collect_source,
    configure_source,
)
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.contract import CollectionStrategy
from services.agents.acceptance import CollectionContract
from tests.integration.test_greenhouse import RAW
from tests.integration.test_spine import PROFILE
from workers.operations import OperationCancelled


class SourceHealthSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'source-health.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode('FIXTURE')
        self.store.save_profile(PROFILE)
        self.source_id = configure_source(self.store, 'snapshot-fixture')

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def source_row(self, store=None):
        with (store or self.store).engine.connect() as connection:
            return dict(connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == self.source_id)).mappings().one())

    def collect(self, jobs, *, status=200, contract=None, operation=None, attempt=None,
                check=None, on_jobs_request=None):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.source_id).values(
                    last_attempt=None,
                    backoff_until=(datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()))

        def response(request):
            if request.url.path.endswith('/jobs'):
                if on_jobs_request is not None:
                    on_jobs_request()
                if status != 200:
                    return httpx.Response(status)
                return httpx.Response(200, json={'jobs': jobs, 'meta': {'total': len(jobs)}})
            return httpx.Response(200, json={'name': 'Fixture Employer'})

        return collect_source(
            self.store, self.source_id, 'fixture', check=check,
            transport=httpx.MockTransport(response), collection_contract=contract,
            parent_operation_id=operation, parent_operation_attempt=attempt,
        )

    def api_snapshot(self):
        with TestClient(create_app(
                self.store, 'http://127.0.0.1:8090', self.root, operation_mode='FIXTURE')) as client:
            source = next(row for row in client.get('/sources').json()['sources']
                          if row['id'] == self.source_id)
        self.assertNotIn('last_collection_operation_id', source)
        self.assertNotIn('last_collection_attempt', source)
        self.assertNotIn('last_collection_duration_ms', source)
        return source['collection_snapshot']

    def test_sources_expose_policy_schedule_without_private_operation_fields(self):
        save_search_profile(self.store, {
            'id': 'source-health-schedule', 'profile_id': 'fixture',
            'name': 'Source health schedule', 'enabled': True,
            'include_titles': ['Engineer'], 'remote': 'ANY',
            'employment_types': [], 'source_ids': [self.source_id],
        })
        with TestClient(create_app(
                self.store, 'http://127.0.0.1:8090', self.root, operation_mode='FIXTURE')) as client:
            source = next(row for row in client.get('/sources').json()['sources']
                          if row['id'] == self.source_id)
            self.assertEqual(source['source_policy_schedule'],
                             {'state': 'ELIGIBLE_NOW', 'eligible_after': None})
            with patch('services.discovery.scheduler.read_source_policy_schedule',
                       side_effect=SQLAlchemyError('synthetic scheduling read unavailable')):
                response = client.get('/sources')
            self.assertEqual(response.status_code, 200)
            fallback = next(row for row in response.json()['sources'] if row['id'] == self.source_id)
            self.assertIsNone(fallback['source_policy_schedule'])

    def test_non_global_collection_lanes_are_excluded(self):
        contract = CollectionContract(items_key='items')
        self.assertTrue(_global_source_snapshot_eligible(
            CollectionStrategy.PUBLIC_JSON, None, None, None, None))
        self.assertFalse(_global_source_snapshot_eligible(
            CollectionStrategy.PUBLIC_JSON, contract, None, None, None))
        self.assertFalse(_global_source_snapshot_eligible(
            CollectionStrategy.BROWSER, None, None, None, None))
        self.assertFalse(_global_source_snapshot_eligible(
            CollectionStrategy.API, None, 123, None, None))
        # Ordinary bound Greenhouse/Lever polling has no special collection
        # operation, but its tenant inventory is still not a global source feed.
        bound_ats_source = {
            'id': 'greenhouse:example', 'provider': 'greenhouse',
            'tenant': 'example', 'company_id': 'company-example',
        }
        self.assertFalse(_global_source_snapshot_eligible(
            CollectionStrategy.API, None, None, bound_ats_source, None))
        self.assertFalse(_global_source_snapshot_eligible(
            CollectionStrategy.API, None, None, None, {'id': 'special-collection-operation'}))

    def test_legacy_unknown_then_measured_zero_survives_reopen(self):
        self.assertIsNone(self.api_snapshot())
        self.assertIsNone(self.source_row()['last_collection_duration_ms'])
        self.collect([])
        snapshot = self.api_snapshot()
        self.assertEqual(snapshot['new_postings'], 0)
        self.assertEqual(snapshot['duplicates'], 0)
        self.assertEqual(snapshot['rejected'], 0)
        self.assertFalse(snapshot['partial'])
        self.assertEqual(snapshot['scope'], 'OBSERVED_BATCH')
        self.assertTrue(snapshot['captured_at'])
        initial_row = self.source_row()
        duration_ms = initial_row['last_collection_duration_ms']
        self.assertIs(type(duration_ms), int)
        self.assertGreaterEqual(duration_ms, 0)
        self.assertEqual(snapshot['duration_ms'], duration_ms)

        self.store.engine.dispose()
        reopened = Store(self.store.url)
        row = self.source_row(reopened)
        self.assertEqual((row['last_collection_new_postings'],
                          row['last_collection_duplicates']), (0, 0))
        self.assertEqual(row['last_collection_at'], snapshot['captured_at'])
        self.assertEqual(row['last_collection_duration_ms'], duration_ms)
        with TestClient(create_app(
                reopened, 'http://127.0.0.1:8090', self.root, operation_mode='FIXTURE')) as client:
            after_reopen = next(row for row in client.get('/sources').json()['sources']
                                if row['id'] == self.source_id)
        self.assertEqual(after_reopen['collection_snapshot'], snapshot)
        reopened.engine.dispose()

    def test_captured_duration_uses_monotonic_clock_and_survives_reopen(self):
        captured_at = datetime.now(timezone.utc).isoformat()
        clock = {'now': 1000.0}
        real_monotonic = time.monotonic
        with (patch('services.discovery.sources.collect._monotonic_clock', side_effect=lambda: clock['now']),
              patch('services.discovery.sources.collect.now', return_value=captured_at)):
            self.assertIs(time.monotonic, real_monotonic)
            self.collect([RAW], on_jobs_request=lambda: clock.__setitem__('now', clock['now'] + 0.375))
        row = self.source_row()
        self.assertEqual(row['last_collection_at'], captured_at)
        self.assertEqual(row['last_collection_new_postings'], 1)
        self.assertEqual(row['last_collection_duration_ms'], 375)

        self.store.engine.dispose()
        reopened = Store(self.store.url)
        try:
            reopened_row = self.source_row(reopened)
            self.assertEqual(reopened_row['last_collection_duration_ms'], 375)
            self.assertEqual(reopened_row['last_collection_at'], captured_at)
        finally:
            reopened.engine.dispose()

    def test_nonfinite_monotonic_clock_stores_typed_null_and_replaces_stale_duration(self):
        self.assertEqual(_monotonic_elapsed_ms(10.0, 10.0), 0)
        self.assertEqual(_monotonic_elapsed_ms(10.0, 10.375), 375)
        self.assertIsNone(_monotonic_elapsed_ms(10.0, 9.5))
        self.assertIsNone(_monotonic_elapsed_ms(10.0, float('nan')))
        self.assertIsNone(_monotonic_elapsed_ms(10.0, float('inf')))
        self.assertIsNone(_monotonic_elapsed_ms(False, 10.0))
        self.assertIsNone(_monotonic_elapsed_ms(0.0, 3_000_000.0))

        clock = {'now': 500.0}
        real_monotonic = time.monotonic
        with patch('services.discovery.sources.collect._monotonic_clock', side_effect=lambda: clock['now']):
            self.collect([RAW], on_jobs_request=lambda: clock.__setitem__('now', clock['now'] + 0.125))
            self.assertEqual(self.source_row()['last_collection_duration_ms'], 125)

            clock['now'] = 600.0
            self.collect([dict(RAW, id=5677)], on_jobs_request=lambda: clock.__setitem__('now', float('nan')))
            self.assertIs(time.monotonic, real_monotonic)
            row = self.source_row()
            self.assertEqual(row['last_collection_new_postings'], 1)
            self.assertIsNone(row['last_collection_duration_ms'])

    def test_new_identities_exact_duplicates_and_rejected_batch_are_source_scoped(self):
        self.collect([RAW, dict(RAW)])
        snapshot = self.api_snapshot()
        self.assertEqual((snapshot['new_postings'], snapshot['duplicates'], snapshot['rejected']), (1, 1, 0))

        invalid = dict(RAW, id=5679, location=['invalid'])
        self.collect([dict(RAW, id=5678), invalid])
        partial = self.api_snapshot()
        self.assertEqual((partial['new_postings'], partial['duplicates'], partial['rejected']), (1, 0, 1))
        self.assertTrue(partial['partial'])

    def test_failure_cancellation_and_ineligible_lanes_preserve_last_qualified_duration(self):
        clock = {'now': 100.0}
        with patch('services.discovery.sources.collect._monotonic_clock', side_effect=lambda: clock['now']):
            self.collect([RAW], on_jobs_request=lambda: clock.__setitem__('now', clock['now'] + 0.25))
        saved = self.api_snapshot()
        saved_duration = self.source_row()['last_collection_duration_ms']
        self.assertEqual(saved_duration, 250)

        with self.assertRaises(ValueError):
            self.collect([], status=503)
        self.assertEqual(self.api_snapshot(), saved)
        self.assertEqual(self.source_row()['last_collection_duration_ms'], saved_duration)

        cancel_flag = {'cancelled': False}

        def check_cancel():
            if cancel_flag['cancelled']:
                raise OperationCancelled('OPERATION_CANCELLED')

        with self.assertRaises(OperationCancelled):
            self.collect(
                [dict(RAW, id=5681)],
                check=check_cancel,
                on_jobs_request=lambda: cancel_flag.__setitem__('cancelled', True),
            )
        self.assertEqual(self.api_snapshot(), saved)
        self.assertEqual(self.source_row()['last_collection_duration_ms'], saved_duration)

        contract = CollectionContract(items_key='items', count_key='expected', expected_count=1)
        self.collect([dict(RAW, id=5680)], contract=contract)
        self.assertEqual(self.api_snapshot(), saved)
        self.assertEqual(self.source_row()['last_collection_duration_ms'], saved_duration)

    def test_current_retry_attempt_replaces_snapshot_and_is_not_projected(self):
        op_id = 'snapshot-discover-operation'
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=op_id, kind='DISCOVER', entity_id='fixture',
                params={'source_id': self.source_id}, state='RUNNING',
                updated_at=now(), attempt_count=1, started_at=now(),
                retry_count=0, recovery_metadata={}, cancel_requested=False,
                lease_expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
            ))
        clock = {'now': 2000.0}
        with patch('services.discovery.sources.collect._monotonic_clock', side_effect=lambda: clock['now']):
            self.collect([RAW], operation=op_id, attempt=1,
                         on_jobs_request=lambda: clock.__setitem__('now', clock['now'] + 0.125))
            first_at = self.api_snapshot()['captured_at']
            self.assertEqual(self.source_row()['last_collection_duration_ms'], 125)
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(m.operations.c.id == op_id).values(
                    attempt_count=2, lease_expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                    updated_at=now(),
                ))
            clock['now'] = 2100.0
            self.collect([dict(RAW, id=5690)], operation=op_id, attempt=2,
                         on_jobs_request=lambda: clock.__setitem__('now', clock['now'] + 0.45))
        snapshot = self.api_snapshot()
        self.assertGreaterEqual(snapshot['captured_at'], first_at)
        row = self.source_row()
        self.assertEqual(row['last_collection_operation_id'], op_id)
        self.assertEqual(row['last_collection_attempt'], 2)
        self.assertEqual(row['last_collection_new_postings'], 1)
        self.assertEqual(row['last_collection_duration_ms'], 450)
        snapshot_before_expiry = self.api_snapshot()
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == op_id).values(
                attempt_count=3, lease_expires_at=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
                updated_at=now(),
            ))
        with self.assertRaises(ValueError):
            self.collect([dict(RAW, id=5691)], operation=op_id, attempt=3)
        self.assertEqual(self.api_snapshot(), snapshot_before_expiry)
        self.assertEqual(self.source_row()['last_collection_duration_ms'], 450)


class SourceHealthSnapshotMigrationTests(unittest.TestCase):
    def test_legacy_rows_remain_unknown_across_upgrade_and_empty_downgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(__file__).resolve().parents[2]
            db_url = f"sqlite:///{(Path(directory) / 'legacy.db').as_posix()}"
            config = Config(str(root / 'alembic.ini'))
            config.set_main_option('script_location', str(root / 'migrations'))
            config.set_main_option('sqlalchemy.url', db_url.replace('%', '%%'))
            with patch.dict(os.environ, {'MJOBS_DATABASE_URL': db_url}):
                command.upgrade(config, '20261213ai01')
                from sqlalchemy import create_engine
                engine = create_engine(db_url)
                try:
                    with engine.begin() as connection:
                        connection.execute(text(
                            "INSERT INTO job_sources "
                            "(id,provider,tenant,name,enabled,strategy,capabilities,poll_interval,concurrency,"
                            "request_timeout,rate_limit,jitter_seconds,health_status,jobs_seen) "
                            "VALUES ('legacy','remotive','default','Legacy',1,'PUBLIC_JSON','{}',3600,1,10,30,0,'HEALTHY',0)"
                        ))
                    command.upgrade(config, 'head')
                    with engine.connect() as connection:
                        row = connection.execute(text(
                            "SELECT last_collection_at,last_collection_new_postings,last_collection_duplicates,"
                            "last_collection_rejected,last_collection_duration_ms "
                            "FROM job_sources WHERE id='legacy'"
                        )).one()
                        self.assertEqual(tuple(row), (None, None, None, None, None))
                    command.downgrade(config, '20261213ai01')
                    command.upgrade(config, 'head')
                    with engine.connect() as connection:
                        self.assertEqual(connection.execute(text(
                            "SELECT name FROM job_sources WHERE id='legacy'"
                        )).scalar_one(), 'Legacy')
                    with engine.begin() as connection:
                        connection.execute(text(
                            "UPDATE job_sources SET last_collection_at='2026-12-13T12:00:00+00:00', "
                            "last_collection_new_postings=0, last_collection_duplicates=0, "
                            "last_collection_rejected=0 WHERE id='legacy'"
                        ))
                    with self.assertRaisesRegex(RuntimeError, 'Refusing to discard source collection snapshot evidence'):
                        command.downgrade(config, '20261213ai01')
                    with engine.connect() as connection:
                        self.assertEqual(connection.execute(text(
                            "SELECT last_collection_new_postings FROM job_sources WHERE id='legacy'"
                        )).scalar_one(), 0)
                finally:
                    engine.dispose()

    def test_legacy_count_snapshot_keeps_null_duration_on_upgrade_and_guards_downgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(__file__).resolve().parents[2]
            db_url = f"sqlite:///{(Path(directory) / 'legacy-sh01.db').as_posix()}"
            config = Config(str(root / 'alembic.ini'))
            config.set_main_option('script_location', str(root / 'migrations'))
            config.set_main_option('sqlalchemy.url', db_url.replace('%', '%%'))
            with patch.dict(os.environ, {'MJOBS_DATABASE_URL': db_url}):
                command.upgrade(config, '20261213sh01')
                from sqlalchemy import create_engine
                engine = create_engine(db_url)
                try:
                    with engine.begin() as connection:
                        connection.execute(text(
                            "INSERT INTO job_sources "
                            "(id,provider,tenant,name,enabled,strategy,capabilities,poll_interval,concurrency,"
                            "request_timeout,rate_limit,jitter_seconds,health_status,jobs_seen,"
                            "last_collection_at,last_collection_new_postings,last_collection_duplicates,"
                            "last_collection_rejected,last_collection_operation_id,last_collection_attempt) "
                            "VALUES ('legacy-sh01','remotive','default','Legacy Snapshot',1,'PUBLIC_JSON','{}',"
                            "3600,1,10,30,0,'HEALTHY',2,'2026-12-13T12:00:00+00:00',2,1,0,'legacy-op',1)"
                        ))
                        connection.execute(text(
                            "INSERT INTO job_sources "
                            "(id,provider,tenant,name,enabled,strategy,capabilities,poll_interval,concurrency,"
                            "request_timeout,rate_limit,jitter_seconds,health_status,jobs_seen) "
                            "VALUES ('unsnapshotted','wwr','default','Unsnapshotted',1,'FEED','{}',"
                            "3600,1,10,30,0,'NOT_CHECKED',0)"
                        ))
                        connection.execute(text(
                            "INSERT INTO companies (id,name,domain) VALUES ('legacy-co','Legacy Co','legacy.example')"
                        ))
                        connection.execute(text(
                            "INSERT INTO company_job_sources "
                            "(id,company_id,provider,tenant,endpoint,discovered_automatically) "
                            "VALUES ('legacy-cs','legacy-co','json_feed','legacy-co','https://legacy.example/jobs.json',0)"
                        ))
                        connection.execute(text(
                            "INSERT INTO company_job_sources "
                            "(id,company_id,provider,tenant,endpoint,discovered_automatically) "
                            "VALUES ('uncompleted-cs','legacy-co','rss','legacy-co','https://legacy.example/jobs.xml',0)"
                        ))
                        connection.execute(text(
                            "INSERT INTO worker_operations (id,kind,entity_id,params,state,updated_at) "
                            "VALUES ('legacy-op','COMPANY_SOURCE_REFRESH','legacy-cs','{}','COMPLETED','2026-12-13T12:00:00+00:00')"
                        ))
                        connection.execute(text(
                            "INSERT INTO company_source_monitoring "
                            "(id,source_id,source_snapshot,\"authorization\",domain_evidence,"
                            "completed_operation_id,created_at,updated_at) "
                            "VALUES ('legacy-cs','legacy-cs','{}','USER_REVIEWED','[]','legacy-op',"
                            "'2026-12-13T12:00:00+00:00','2026-12-13T12:00:00+00:00')"
                        ))
                        connection.execute(text(
                            "INSERT INTO company_source_monitoring "
                            "(id,source_id,source_snapshot,\"authorization\",domain_evidence,"
                            "completed_operation_id,created_at,updated_at) "
                            "VALUES ('uncompleted-cs','uncompleted-cs','{}','USER_REVIEWED','[]',NULL,"
                            "'2026-12-13T12:00:00+00:00','2026-12-13T12:00:00+00:00')"
                        ))
                    command.upgrade(config, 'head')
                    with engine.connect() as connection:
                        row = connection.execute(text(
                            "SELECT last_collection_at,last_collection_new_postings,last_collection_duplicates,"
                            "last_collection_rejected,last_collection_operation_id,last_collection_attempt,"
                            "last_collection_duration_ms FROM job_sources WHERE id='legacy-sh01'"
                        )).one()
                        self.assertEqual(tuple(row), (
                            '2026-12-13T12:00:00+00:00', 2, 1, 0, 'legacy-op', 1, None,
                        ))
                        monitor_row = connection.execute(text(
                            "SELECT completed_operation_id,last_collection_duration_ms,"
                            "last_collection_new_postings,last_collection_duplicates "
                            "FROM company_source_monitoring WHERE id='legacy-cs'"
                        )).one()
                        self.assertEqual(tuple(monitor_row), ('legacy-op', None, None, None))
                    with self.assertRaises(IntegrityError):
                        with engine.begin() as connection:
                            connection.execute(text(
                                "UPDATE job_sources SET last_collection_duration_ms=-1 WHERE id='legacy-sh01'"
                            ))
                    with self.assertRaises(IntegrityError):
                        with engine.begin() as connection:
                            connection.execute(text(
                                "UPDATE job_sources SET last_collection_duration_ms=10 WHERE id='unsnapshotted'"
                            ))
                    with self.assertRaises(IntegrityError):
                        with engine.begin() as connection:
                            connection.execute(text(
                                "UPDATE company_source_monitoring SET last_collection_duration_ms=-1 WHERE id='legacy-cs'"
                            ))
                    with self.assertRaises(IntegrityError):
                        with engine.begin() as connection:
                            connection.execute(text(
                                "UPDATE company_source_monitoring SET last_collection_duration_ms=10 WHERE id='uncompleted-cs'"
                            ))
                    for bad_sql in (
                        "UPDATE company_source_monitoring SET last_collection_new_postings=-1 WHERE id='legacy-cs'",
                        "UPDATE company_source_monitoring SET last_collection_duplicates=-1 WHERE id='legacy-cs'",
                        "UPDATE company_source_monitoring SET last_collection_new_postings=1 WHERE id='uncompleted-cs'",
                        "UPDATE company_source_monitoring SET last_collection_duplicates=1 WHERE id='uncompleted-cs'",
                    ):
                        with self.assertRaises(IntegrityError):
                            with engine.begin() as connection:
                                connection.execute(text(bad_sql))
                    command.downgrade(config, '20261213sh01')
                    with engine.connect() as connection:
                        self.assertEqual(connection.execute(text(
                            "SELECT last_collection_new_postings,last_collection_duplicates "
                            "FROM job_sources WHERE id='legacy-sh01'"
                        )).one(), (2, 1))
                        self.assertEqual(connection.execute(text(
                            "SELECT completed_operation_id FROM company_source_monitoring WHERE id='legacy-cs'"
                        )).scalar_one(), 'legacy-op')
                    command.upgrade(config, 'head')
                    with engine.begin() as connection:
                        connection.execute(text(
                            "UPDATE company_source_monitoring SET last_collection_duration_ms=88 WHERE id='legacy-cs'"
                        ))
                    with self.assertRaisesRegex(RuntimeError, 'Refusing to discard source collection duration evidence'):
                        command.downgrade(config, '20261213sh01')
                    with engine.begin() as connection:
                        connection.execute(text(
                            "UPDATE company_source_monitoring SET last_collection_duration_ms=NULL,"
                            "last_collection_new_postings=1,last_collection_duplicates=0 WHERE id='legacy-cs'"
                        ))
                    with self.assertRaisesRegex(RuntimeError, 'Refusing to discard company source collection count evidence'):
                        command.downgrade(config, '20261213sh01')
                    with engine.begin() as connection:
                        connection.execute(text(
                            "UPDATE company_source_monitoring SET last_collection_new_postings=NULL,"
                            "last_collection_duplicates=NULL WHERE id='legacy-cs'"
                        ))
                        connection.execute(text(
                            "UPDATE job_sources SET last_collection_duration_ms=42 WHERE id='legacy-sh01'"
                        ))
                    with self.assertRaisesRegex(RuntimeError, 'Refusing to discard source collection duration evidence'):
                        command.downgrade(config, '20261213sh01')
                    with engine.connect() as connection:
                        self.assertEqual(connection.execute(text(
                            "SELECT last_collection_duration_ms FROM job_sources WHERE id='legacy-sh01'"
                        )).scalar_one(), 42)
                finally:
                    engine.dispose()
