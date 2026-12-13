"""Verification-only monitored source behavior and crash receipt recovery."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.audit_history import record_company_source_enrolled
from services.company_discovery.domains import record_company_domain
from services.company_discovery.monitoring import (
    configure_monitoring, queue_refresh, queue_verify, source_version,
)
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE
from workers.operations import company_refresh_saved, recover_expired
from workers.tasks import execute_operation


class CompanySourceVerification82Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'verify.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode('PERSONAL')
        self.store.save_profile(copy.deepcopy(PROFILE))
        save_search_profile(self.store, dict(id='verify-search', profile_id='fixture',
            name='Verification fixture', source_ids=[]))
        self.company = identity('verify-only-employer', 'https://verify.example')
        with self.store.engine.begin() as c:
            upsert(c, m.companies, dict(id=self.company, name='Verify Employer', domain=''))
        self.source = upsert_company_job_source(self.store, company_id=self.company,
            provider='json_feed', tenant_identifier=self.company,
            career_url='https://verify.example/careers',
            public_api_url='https://verify.example/jobs.json', collection_strategy='PUBLIC_JSON',
            enabled=True, discovered_automatically=True, confidence=.45)
        with self.store.engine.begin() as c:
            record_company_source_enrolled(c, 'fixture', self.company, self.source['id'])
        self.domain = record_company_domain(self.store, self.company, 'verify.example',
            'VERIFIED_EXISTING_DOMAIN', ['Synthetic fixture authority'])
        configure_monitoring(self.store, self.source['id'], source_version(self.source), 0, 3600)
        self.env = dict(MJOBS_DATABASE_URL=self.store.url, MJOBS_OPERATION_MODE='PERSONAL',
            MJOBS_REDIS_URL='redis://127.0.0.1:1/0', MJOBS_OUTPUT_DIR=str(self.root / 'out'))
        self.pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/careers': '<link rel="alternate" type="application/feed+json" href="/jobs.json">',
            '/jobs.json': json.dumps({'version': 'https://jsonfeed.org/version/1.1', 'items': [
                {'id': 'synthetic-job', 'title': 'Synthetic Engineer',
                 'content_text': 'Synthetic skills', 'url': 'https://verify.example/jobs/1'}]}),
            '/jobs/1': '<html>synthetic</html>',
        }
        self.requests = []

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def fetch(self, url, _deadline):
        self.requests.append(url)
        request = httpx.Request('GET', url)
        return httpx.Response(200, text=self.pages.get(request.url.path, ''), request=request,
            headers={'content-type': 'application/feed+json' if request.url.path == '/jobs.json'
                     else 'text/html'})

    def run_operation(self, operation_id):
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, '_request_once', side_effect=self.fetch):
            return execute_operation(operation_id)

    def verify(self, request_id='verify-request-1'):
        return queue_verify(self.store, self.source['id'], 'fixture', source_version(self.source),
            1, request_id)

    def test_verify_receipt_replays_after_worker_ack_gap_without_import_or_health_write(self):
        with self.store.engine.connect() as c:
            before_source = dict(c.execute(select(m.company_sources)).mappings().one())
            before_monitor = dict(c.execute(select(m.company_source_monitoring)).mappings().one())
        queued = self.verify()
        result = self.run_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'COMPLETED', result)
        with self.store.engine.begin() as c:
            c.execute(update(m.operations).where(m.operations.c.id == queued['operation_id']).values(
                state='RUNNING', lease_expires_at='2000-01-01T00:00:00+00:00',
                completed_at=None, error=None, cancel_requested=True))
        recover_expired(self.store)
        with self.store.engine.connect() as c:
            operation = dict(c.execute(select(m.operations).where(
                m.operations.c.id == queued['operation_id'])).mappings().one())
            self.assertTrue(company_refresh_saved(c, operation))
            self.assertEqual(operation['state'], 'COMPLETED')
        with patch.object(PublicCompanyClient, '_request_once', side_effect=AssertionError('replay fetched')):
            from services.company_discovery.monitoring import refresh_company_source
            replay = refresh_company_source(self.store, operation)
        self.assertEqual(replay['status'], 'ENDPOINT_AVAILABLE')
        self.assertEqual(self.store.count('canonical_jobs'), 0)
        self.assertEqual(self.store.count('source_quality_observations'), 0)
        with self.store.engine.connect() as c:
            after_source = dict(c.execute(select(m.company_sources)).mappings().one())
            after_monitor = dict(c.execute(select(m.company_source_monitoring)).mappings().one())
        self.assertEqual(after_source, before_source)
        for field in ('status', 'last_error', 'failure_count', 'last_attempt',
                      'last_collection_duration_ms', 'last_collection_new_postings',
                      'last_collection_duplicates', 'completed_operation_id'):
            self.assertEqual(after_monitor[field], before_monitor[field], field)
        self.assertEqual(len([url for url in self.requests if not url.endswith('/robots.txt')]), 2)

    def test_legacy_refresh_without_mode_still_imports(self):
        queued = queue_refresh(self.store, self.source['id'], 'fixture')
        result = self.run_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'COMPLETED', result)
        self.assertEqual(self.store.count('canonical_jobs'), 1)

    def test_wrong_profile_and_stale_source_are_refused_before_io(self):
        wrong_profile = copy.deepcopy(PROFILE)
        wrong_profile['id'] = 'unassociated'
        self.store.save_profile(wrong_profile)
        with self.assertRaisesRegex(ValueError, 'OUT_OF_SCOPE'):
            queue_verify(self.store, self.source['id'], 'unassociated', source_version(self.source), 1, 'wrong-profile')
        with self.assertRaisesRegex(ValueError, 'SOURCE_VERSION_CONFLICT'):
            queue_verify(self.store, self.source['id'], 'fixture', '0' * 64, 1, 'stale-source')
        self.assertEqual(self.requests, [])

    def test_revoked_domain_authority_blocks_queued_verify_before_fetch(self):
        queued = self.verify()
        with self.store.engine.begin() as c:
            c.execute(update(m.company_domains).where(m.company_domains.c.id == self.domain['id'])
                .values(verified=False))
        result = self.run_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'BLOCKED', result)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.store.count('canonical_jobs'), 0)

    def test_invalid_verify_mode_fails_closed_without_normal_refresh_import(self):
        queued = self.verify('malformed-mode')
        with self.store.engine.begin() as c:
            c.execute(update(m.operations).where(m.operations.c.id == queued['operation_id']).values(
                params={'source_id': self.source['id'], 'execution_mode': 'VERIFY',
                    'monitoring_revision': 1, 'profile_ids': ['fixture'], 'manual': True,
                    'verification': {'version': '1'}}))
        result = self.run_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'BLOCKED', result)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.store.count('canonical_jobs'), 0)

    def test_changed_feed_is_a_typed_receipt_without_health_mutation(self):
        queued = self.verify('changed-feed')
        self.pages['/careers'] = '<html>no feed declaration</html>'
        result = self.run_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'COMPLETED', result)
        with self.store.engine.connect() as c:
            receipt = c.execute(select(m.audit.c.payload).where(
                m.audit.c.action == 'COMPANY_SOURCE_VERIFIED',
                m.audit.c.payload['request_id'].as_string() == 'changed-feed')).scalar_one()
        self.assertEqual(receipt['result'], 'ENDPOINT_CHANGED')
        self.assertEqual(receipt['error_code'], 'MONITOR_FEED_CHANGED')
        self.assertEqual(self.store.count('canonical_jobs'), 0)

    def test_verify_intent_cannot_recover_from_normal_refresh_receipt(self):
        queued = self.verify()
        with self.store.engine.begin() as c:
            c.execute(m.audit.insert().values(id=identity('fake-normal-receipt'),
                entity_id=self.source['id'], action='COMPANY_SOURCE_REFRESHED',
                payload={'company_source_id': self.source['id'], 'operation_id': queued['operation_id']},
                timestamp='2026-12-13T00:00:00+00:00'))
            c.execute(update(m.operations).where(m.operations.c.id == queued['operation_id']).values(
                params={'source_id': self.source['id'], 'execution_mode': 'VERIFY',
                    'monitoring_revision': 1, 'profile_ids': ['fixture'], 'manual': True,
                    'verification': {'malformed': True}}))
            op = dict(c.execute(select(m.operations).where(
                m.operations.c.id == queued['operation_id'])).mappings().one())
            self.assertFalse(company_refresh_saved(c, op))


if __name__ == '__main__':
    unittest.main()
