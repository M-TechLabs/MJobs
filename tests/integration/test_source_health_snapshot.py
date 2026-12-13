"""Source-wide observed counts are durable, qualified, and profile-independent."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, now
from services.discovery.sources.collect import (
    _global_source_snapshot_eligible,
    collect_source,
    configure_source,
)
from services.discovery.sources.contract import CollectionStrategy
from services.agents.acceptance import CollectionContract
from tests.integration.test_greenhouse import RAW
from tests.integration.test_spine import PROFILE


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

    def collect(self, jobs, *, status=200, contract=None, operation=None, attempt=None):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.source_id).values(
                    last_attempt=None,
                    backoff_until=(datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()))

        def response(request):
            if request.url.path.endswith('/jobs'):
                if status != 200:
                    return httpx.Response(status)
                return httpx.Response(200, json={'jobs': jobs, 'meta': {'total': len(jobs)}})
            return httpx.Response(200, json={'name': 'Fixture Employer'})

        return collect_source(
            self.store, self.source_id, 'fixture',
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
        return source['collection_snapshot']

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
        self.collect([])
        snapshot = self.api_snapshot()
        self.assertEqual(snapshot['new_postings'], 0)
        self.assertEqual(snapshot['duplicates'], 0)
        self.assertEqual(snapshot['rejected'], 0)
        self.assertFalse(snapshot['partial'])
        self.assertEqual(snapshot['scope'], 'OBSERVED_BATCH')
        self.assertTrue(snapshot['captured_at'])

        self.store.engine.dispose()
        reopened = Store(self.store.url)
        with reopened.engine.connect() as connection:
            row = connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == self.source_id)).mappings().one()
            self.assertEqual((row['last_collection_new_postings'],
                              row['last_collection_duplicates']), (0, 0))
            self.assertEqual(row['last_collection_at'], snapshot['captured_at'])
        with TestClient(create_app(
                reopened, 'http://127.0.0.1:8090', self.root, operation_mode='FIXTURE')) as client:
            after_reopen = next(row for row in client.get('/sources').json()['sources']
                                if row['id'] == self.source_id)
        self.assertEqual(after_reopen['collection_snapshot'], snapshot)
        reopened.engine.dispose()

    def test_new_identities_exact_duplicates_and_rejected_batch_are_source_scoped(self):
        self.collect([RAW, dict(RAW)])
        snapshot = self.api_snapshot()
        self.assertEqual((snapshot['new_postings'], snapshot['duplicates'], snapshot['rejected']), (1, 1, 0))

        invalid = dict(RAW, id=5679, location=['invalid'])
        self.collect([dict(RAW, id=5678), invalid])
        partial = self.api_snapshot()
        self.assertEqual((partial['new_postings'], partial['duplicates'], partial['rejected']), (1, 0, 1))
        self.assertTrue(partial['partial'])

    def test_failure_and_explicitly_bounded_refresh_keep_last_qualified_snapshot(self):
        self.collect([RAW])
        saved = self.api_snapshot()
        with self.assertRaises(ValueError):
            self.collect([], status=503)
        self.assertEqual(self.api_snapshot(), saved)

        contract = CollectionContract(items_key='items', count_key='expected', expected_count=1)
        self.collect([dict(RAW, id=5680)], contract=contract)
        self.assertEqual(self.api_snapshot(), saved)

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
        self.collect([RAW], operation=op_id, attempt=1)
        first_at = self.api_snapshot()['captured_at']
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == op_id).values(
                attempt_count=2, lease_expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                updated_at=now(),
            ))
        self.collect([dict(RAW, id=5690)], operation=op_id, attempt=2)
        snapshot = self.api_snapshot()
        self.assertGreaterEqual(snapshot['captured_at'], first_at)
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == self.source_id)).mappings().one()
        self.assertEqual(row['last_collection_operation_id'], op_id)
        self.assertEqual(row['last_collection_attempt'], 2)
        self.assertEqual(row['last_collection_new_postings'], 1)
        snapshot_before_expiry = self.api_snapshot()
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == op_id).values(
                attempt_count=3, lease_expires_at=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
                updated_at=now(),
            ))
        with self.assertRaises(ValueError):
            self.collect([dict(RAW, id=5691)], operation=op_id, attempt=3)
        self.assertEqual(self.api_snapshot(), snapshot_before_expiry)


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
                            "last_collection_rejected FROM job_sources WHERE id='legacy'"
                        )).one()
                        self.assertEqual(tuple(row), (None, None, None, None))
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
