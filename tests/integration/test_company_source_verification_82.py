"""Verification-only monitored source behavior and crash receipt recovery."""
import copy
import json
import os
import tempfile
import unittest
from urllib.parse import quote
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select, update
from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now, upsert
from services.audit_history import record_company_source_enrolled
from services.company_discovery.domains import record_company_domain
from services.company_discovery.monitoring import (
    _read_verify_receipt, configure_monitoring, queue_refresh, queue_verify, source_version,
)
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE
from workers.operations import MAX_ATTEMPTS, claim, company_refresh_saved, recover_expired, request_cancel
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
        def respond(request):
            self.requests.append(str(request.url))
            return httpx.Response(200, text=self.pages.get(request.url.path, ''), request=request,
                headers={'content-type': 'application/feed+json' if request.url.path == '/jobs.json'
                         else 'text/html'})
        with httpx.MockTransport(respond) as transport:
            request = httpx.Request('GET', url)
            return transport.handle_request(request)

    def run_operation(self, operation_id):
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, '_request_once', side_effect=self.fetch):
            return execute_operation(operation_id)

    def verify(self, request_id='verify-request-1'):
        return queue_verify(self.store, self.source['id'], 'fixture', source_version(self.source),
            1, request_id)

    def set_prior_monitor(self, label='prior'):
        from workers.dispatch import enqueue_operation
        with self.store.engine.begin() as c:
            prior_id = enqueue_operation(None, 'COMPANY_SOURCE_REFRESH', self.source['id'],
                {'source_id': self.source['id'], 'monitoring_revision': 1, 'profile_ids': ['fixture'],
                 'manual': False}, connection=c, task_key=f'synthetic-prior-monitor-operation-{label}')
            c.execute(update(m.operations).where(m.operations.c.id == prior_id).values(
                state='FAILED', error='SYNTHETIC_PRIOR', completed_at=now()))
            c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id']).values(
                    operation_id=prior_id, status='HEALTHY', last_attempt=None))
        return prior_id

    def monitor(self):
        with self.store.engine.connect() as c:
            return dict(c.execute(select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id'])).mappings().one())

    def operation(self, operation_id):
        with self.store.engine.connect() as c:
            return dict(c.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())

    def api(self):
        return TestClient(create_app(self.store, 'http://127.0.0.1:1', self.root,
            'redis://127.0.0.1:1/0', operation_mode='PERSONAL'))

    def verify_path(self, request_id):
        return f"/profiles/fixture/company-sources/{self.source['id']}/verifications/{request_id}"

    def verify_path_for(self, profile_id, request_id, source_id=None):
        source_id = source_id or self.source['id']
        return f"/profiles/{quote(profile_id, safe='')}/company-sources/{source_id}/verifications/{request_id}"

    def test_api_verify_preserves_padded_profile_identity_and_scope(self):
        padded_profile_id = ' fixture '
        padded_profile = copy.deepcopy(PROFILE)
        padded_profile['id'] = padded_profile_id
        self.store.save_profile(padded_profile)
        save_search_profile(self.store, dict(id='verify-search-padded', profile_id=padded_profile_id,
            name='Padded identity fixture', source_ids=[]))
        padded_company = identity('verify-only-employer-padded', 'https://padded.verify.example')
        with self.store.engine.begin() as c:
            upsert(c, m.companies, dict(id=padded_company, name='Padded Verify Employer', domain=''))
        padded_source = upsert_company_job_source(self.store, company_id=padded_company,
            provider='json_feed', tenant_identifier=padded_company,
            career_url='https://padded.verify.example/careers',
            public_api_url='https://padded.verify.example/jobs.json',
            collection_strategy='PUBLIC_JSON', enabled=True,
            discovered_automatically=True, confidence=.45)
        with self.store.engine.begin() as c:
            record_company_source_enrolled(c, padded_profile_id, padded_company, padded_source['id'])
        record_company_domain(self.store, padded_company, 'padded.verify.example',
            'VERIFIED_EXISTING_DOMAIN', ['Synthetic padded-profile authority'])
        configure_monitoring(self.store, padded_source['id'], source_version(padded_source), 0, 3600)
        with self.api() as client:
            padded = client.post(f"/company-sources/{padded_source['id']}/verify", json={
                'profile_id': padded_profile_id, 'source_version': source_version(padded_source),
                'monitoring_revision': 1, 'request_id': 'padded-only'})
            self.assertEqual(padded.status_code, 202, padded.text)
            padded_operation_id = padded.json()['operation_id']
            regular = client.post(f"/company-sources/{self.source['id']}/verify", json={
                'profile_id': 'fixture', 'source_version': source_version(self.source),
                'monitoring_revision': 1, 'request_id': 'regular-only'})
            self.assertEqual(regular.status_code, 202, regular.text)
            regular_operation_id = regular.json()['operation_id']
            self.assertNotEqual(padded_operation_id, regular_operation_id)
            with self.store.engine.connect() as c:
                saved = c.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == padded_source['id'],
                    m.audit.c.action == 'COMPANY_SOURCE_VERIFY_REQUEST').order_by(
                    m.audit.c.timestamp)).scalars().all()
                self.assertEqual([item['profile_id'] for item in saved], [padded_profile_id])
                padded_operation = c.execute(select(m.operations).where(
                    m.operations.c.id == padded_operation_id)).mappings().one()
                self.assertEqual(padded_operation['params']['profile_ids'], [padded_profile_id])
                self.assertEqual(padded_operation['params']['verification']['profile_id'], padded_profile_id)
                audit_count = len(c.execute(select(m.audit.c.id)).all())
                operation_count = len(c.execute(select(m.operations.c.id)).all())
            padded_status = client.get(self.verify_path_for(
                padded_profile_id, 'padded-only', padded_source['id']))
            self.assertEqual(padded_status.status_code, 200, padded_status.text)
            self.assertEqual(padded_status.json(), {'profile_id': padded_profile_id,
                'source_id': padded_source['id'], 'request_id': 'padded-only',
                'operation_id': padded_operation_id, 'operation_status': 'QUEUED',
                'verification_status': None, 'error_category': None})
            regular_status = client.get(self.verify_path_for(
                'fixture', 'regular-only', self.source['id']))
            self.assertEqual(regular_status.status_code, 200, regular_status.text)
            self.assertEqual(regular_status.json(), {'profile_id': 'fixture',
                'source_id': self.source['id'], 'request_id': 'regular-only',
                'operation_id': regular_operation_id, 'operation_status': 'QUEUED',
                'verification_status': None, 'error_category': None})
            self.assertEqual(client.get(self.verify_path_for(
                padded_profile_id, 'regular-only', padded_source['id'])).status_code, 404)
            self.assertEqual(client.get(self.verify_path_for(
                'fixture', 'padded-only', padded_source['id'])).status_code, 404)
            with self.store.engine.connect() as c:
                self.assertEqual(len(c.execute(select(m.audit.c.id)).all()), audit_count)
                self.assertEqual(len(c.execute(select(m.operations.c.id)).all()), operation_count)
            self.assertEqual(self.requests, [])

    def test_api_verify_queues_exact_request_and_get_is_read_only(self):
        with self.store.engine.connect() as c:
            source_before = dict(c.execute(select(m.company_sources)).mappings().one())
        monitor_before = self.monitor()
        payload = dict(profile_id='fixture', source_version=source_version(self.source),
            monitoring_revision=1, request_id='api-fresh')
        with self.api() as client:
            queued = client.post(f"/company-sources/{self.source['id']}/verify", json=payload)
            self.assertEqual(queued.status_code, 202, queued.text)
            response = queued.json()
            self.assertEqual(set(response), {'profile_id', 'source_id', 'request_id', 'operation_id', 'status'})
            self.assertEqual(response, {'profile_id': 'fixture', 'source_id': self.source['id'],
                'request_id': 'api-fresh', 'operation_id': response['operation_id'], 'status': 'QUEUED'})
            with self.store.engine.connect() as c:
                operations_before_get = len(c.execute(select(m.operations.c.id)).all())
            queued_status = client.get(self.verify_path('api-fresh'))
            self.assertEqual(queued_status.status_code, 200, queued_status.text)
            self.assertEqual(queued_status.json(), {'profile_id': 'fixture', 'source_id': self.source['id'],
                'request_id': 'api-fresh', 'operation_id': response['operation_id'],
                'operation_status': 'QUEUED', 'verification_status': None, 'error_category': None})
            with self.store.engine.connect() as c:
                self.assertEqual(len(c.execute(select(m.operations.c.id)).all()), operations_before_get)
            self.assertEqual(self.requests, [])
            self.assertEqual(client.get(self.verify_path('foreign-request')).status_code, 404)
            self.assertEqual(client.get(
                f"/profiles/other/company-sources/{self.source['id']}/verifications/api-fresh").status_code, 404)
            stale = client.post(f"/company-sources/{self.source['id']}/verify", json={
                **payload, 'request_id': 'api-stale', 'monitoring_revision': 2})
            self.assertEqual(stale.status_code, 409, stale.text)
            stale_source = client.post(f"/company-sources/{self.source['id']}/verify", json={
                **payload, 'request_id': 'api-stale-source', 'source_version': '0' * 64})
            self.assertEqual(stale_source.status_code, 409, stale_source.text)
            wrong_profile = client.post(f"/company-sources/{self.source['id']}/verify", json={
                **payload, 'request_id': 'api-foreign', 'profile_id': 'unassociated'})
            self.assertEqual(wrong_profile.status_code, 409, wrong_profile.text)
            malformed = client.post(f"/company-sources/{self.source['id']}/verify", json={
                **payload, 'request_id': 'api-malformed', 'monitoring_revision': True})
            self.assertEqual(malformed.status_code, 422, malformed.text)
        with self.store.engine.connect() as c:
            self.assertEqual(dict(c.execute(select(m.company_sources)).mappings().one()), source_before)
        after_monitor = self.monitor()
        for field in ('status', 'last_error', 'failure_count', 'last_attempt',
                      'last_collection_duration_ms', 'last_collection_new_postings',
                      'last_collection_duplicates', 'completed_operation_id'):
            self.assertEqual(after_monitor[field], monitor_before[field], field)

    def test_api_get_replays_exact_result_after_store_reopen_and_rejects_tamper(self):
        request_id = 'api-terminal'
        payload = dict(profile_id='fixture', source_version=source_version(self.source),
            monitoring_revision=1, request_id=request_id)
        with self.api() as client:
            queued = client.post(f"/company-sources/{self.source['id']}/verify", json=payload)
            self.assertEqual(queued.status_code, 202, queued.text)
            operation_id = queued.json()['operation_id']
        result = self.run_operation(operation_id)
        self.assertEqual(result['status'], 'COMPLETED', result)
        self.assertEqual(self.store.count('canonical_jobs'), 0)
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        with self.api() as client:
            response = client.get(self.verify_path(request_id))
            self.assertEqual(response.status_code, 200, response.text)
            expected = {'profile_id', 'source_id', 'request_id', 'operation_id',
                'operation_status', 'verification_status', 'error_category'}
            self.assertEqual(set(response.json()), expected)
            self.assertEqual(response.json(), {'profile_id': 'fixture', 'source_id': self.source['id'],
                'request_id': request_id, 'operation_id': operation_id,
                'operation_status': 'COMPLETED', 'verification_status': 'ENDPOINT_AVAILABLE',
                'error_category': None})
            self.assertEqual(self.requests, ['https://verify.example/robots.txt',
                'https://verify.example/careers', 'https://verify.example/jobs.json'])
            with self.store.engine.begin() as c:
                receipt = dict(c.execute(select(m.audit).where(
                    m.audit.c.action == 'COMPANY_SOURCE_VERIFIED',
                    m.audit.c.payload['request_id'].as_string() == request_id)).mappings().one())
                tampered = dict(receipt['payload'])
                tampered['operation_id'] = 'foreign-operation'
                c.execute(update(m.audit).where(m.audit.c.id == receipt['id']).values(payload=tampered))
            rejected = client.get(self.verify_path(request_id))
            self.assertEqual(rejected.status_code, 409, rejected.text)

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

    def test_changed_feed_stays_unavailable_on_first_failure_without_health_mutation(self):
        queued = self.verify('changed-feed')
        self.pages['/careers'] = '<html>no feed declaration</html>'
        result = self.run_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'COMPLETED', result)
        with self.store.engine.connect() as c:
            receipt = c.execute(select(m.audit.c.payload).where(
                m.audit.c.action == 'COMPANY_SOURCE_VERIFIED',
                m.audit.c.payload['request_id'].as_string() == 'changed-feed')).scalar_one()
        self.assertEqual(receipt['result'], 'ENDPOINT_UNAVAILABLE')
        self.assertEqual(receipt['error_code'], 'ENDPOINT_UNAVAILABLE')
        self.assertEqual(receipt['consecutive_verification_failures'], 1)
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

    def test_receipt_recovery_rejects_bool_and_non_string_corruption(self):
        queued = self.verify('corrupt-receipt')
        self.assertEqual(self.run_operation(queued['operation_id'])['status'], 'COMPLETED')
        operation = self.operation(queued['operation_id'])
        spec = operation['params']['verification']
        with self.store.engine.begin() as c:
            receipt = dict(c.execute(select(m.audit).where(
                m.audit.c.action == 'COMPANY_SOURCE_VERIFIED',
                m.audit.c.payload['request_id'].as_string() == 'corrupt-receipt')).mappings().one())
        corruptions = [('version', True), ('monitoring_revision', True), ('result', []), ('result', {})]
        for key, value in corruptions:
            with self.subTest(field=key, value_type=type(value).__name__):
                payload = dict(receipt['payload'])
                payload[key] = value
                with self.store.engine.begin() as c:
                    c.execute(update(m.audit).where(m.audit.c.id == receipt['id']).values(payload=payload))
                    self.assertFalse(_read_verify_receipt(c, operation, spec))
                    self.assertFalse(company_refresh_saved(c, operation))
        with self.store.engine.begin() as c:
            c.execute(update(m.operations).where(m.operations.c.id == queued['operation_id']).values(
                state='RUNNING', lease_expires_at='2000-01-01T00:00:00+00:00',
                completed_at=None, error=None, cancel_requested=False))
        cancelled = request_cancel(self.store, queued['operation_id'])
        self.assertNotEqual(cancelled.get('reason'), 'REFRESH_ALREADY_SAVED')
        recover_expired(self.store)
        self.assertEqual(self.operation(queued['operation_id'])['state'], 'CANCELLED')

    def test_admission_binds_previous_pointer_status_and_operation_identity(self):
        prior_id = self.set_prior_monitor()
        queued = self.verify('tampered-prior-state')
        operation = self.operation(queued['operation_id'])
        params = dict(operation['params'])
        spec = dict(params['verification'])
        spec['prior_operation_id'] = None
        spec['prior_status'] = 'IDLE'
        params['verification'] = spec
        with self.store.engine.begin() as c:
            c.execute(update(m.operations).where(m.operations.c.id == queued['operation_id']).values(params=params))
        result = self.run_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'BLOCKED', result)
        monitor = self.monitor()
        self.assertEqual(monitor['operation_id'], prior_id)
        self.assertEqual(monitor['status'], 'HEALTHY')

    def test_queued_verify_cancellation_releases_only_its_admitted_pointer(self):
        prior_id = self.set_prior_monitor()
        queued = self.verify('cancel-queued')
        cancelled = request_cancel(self.store, queued['operation_id'])
        self.assertEqual(cancelled['state'], 'CANCELLED')
        monitor = self.monitor()
        self.assertEqual(monitor['operation_id'], prior_id)
        self.assertEqual(monitor['status'], 'HEALTHY')
        self.assertEqual(monitor['failure_count'], 0)

    def test_running_verify_cancellation_releases_its_admitted_pointer(self):
        prior_id = self.set_prior_monitor()
        queued = self.verify('cancel-running')
        claim(self.store, queued['operation_id'])
        cancelled = request_cancel(self.store, queued['operation_id'])
        self.assertTrue(cancelled['cancel_requested'])
        monitor = self.monitor()
        self.assertEqual(monitor['operation_id'], prior_id)
        self.assertEqual(monitor['status'], 'HEALTHY')

    def test_terminal_cleanup_never_overwrites_a_later_monitor_pointer(self):
        self.set_prior_monitor()
        queued = self.verify('later-pointer')
        later_id = self.set_prior_monitor('later')
        result = self.run_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'BLOCKED', result)
        monitor = self.monitor()
        self.assertEqual(monitor['operation_id'], later_id)
        self.assertEqual(monitor['status'], 'HEALTHY')

    def test_revoked_authority_terminal_failure_releases_verify_pointer(self):
        prior_id = self.set_prior_monitor()
        queued = self.verify('revoke-release')
        with self.store.engine.begin() as c:
            c.execute(update(m.company_domains).where(m.company_domains.c.id == self.domain['id'])
                .values(verified=False))
        result = self.run_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'BLOCKED', result)
        self.assertEqual(self.monitor()['operation_id'], prior_id)

    def test_invalid_intent_terminal_failure_releases_from_admission_not_params(self):
        prior_id = self.set_prior_monitor()
        queued = self.verify('invalid-release')
        with self.store.engine.begin() as c:
            c.execute(update(m.operations).where(m.operations.c.id == queued['operation_id']).values(
                params={'source_id': self.source['id'], 'execution_mode': 'VERIFY',
                    'monitoring_revision': 1, 'profile_ids': ['fixture'], 'manual': True,
                    'verification': {'version': 'bad'}}))
        result = self.run_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'BLOCKED', result)
        self.assertEqual(self.monitor()['operation_id'], prior_id)

    def test_expired_terminal_recovery_releases_verify_pointer_without_receipt(self):
        prior_id = self.set_prior_monitor()
        queued = self.verify('expired-no-receipt')
        claim(self.store, queued['operation_id'])
        with self.store.engine.begin() as c:
            c.execute(update(m.operations).where(m.operations.c.id == queued['operation_id']).values(
                attempt_count=MAX_ATTEMPTS, lease_expires_at='2000-01-01T00:00:00+00:00'))
        recover_expired(self.store)
        operation = self.operation(queued['operation_id'])
        self.assertEqual(operation['state'], 'DEAD_LETTERED')
        self.assertEqual(self.monitor()['operation_id'], prior_id)
        self.assertEqual(self.monitor()['status'], 'HEALTHY')

    def test_unexpected_fetch_error_is_reduced_to_fixed_safe_code(self):
        queued = self.verify('safe-error')
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, '_request_once', side_effect=RuntimeError('SYNTHETIC_PRIVATE_DETAIL')):
            result = execute_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'COMPLETED', result)
        with self.store.engine.connect() as c:
            payload = c.execute(select(m.audit.c.payload).where(
                m.audit.c.action == 'COMPANY_SOURCE_VERIFIED',
                m.audit.c.payload['request_id'].as_string() == 'safe-error')).scalar_one()
        self.assertEqual(payload['error_code'], 'ENDPOINT_UNAVAILABLE')
        self.assertNotIn('SYNTHETIC_PRIVATE_DETAIL', json.dumps(payload))

    def test_timeout_terminal_path_releases_verify_pointer(self):
        from workers.operations import OperationTimedOut
        prior_id = self.set_prior_monitor()
        queued = self.verify('timeout-release')
        with patch.dict(os.environ, self.env), patch(
                'workers.tasks.check_cancelled', side_effect=OperationTimedOut('OPERATION_TIMEOUT')):
            result = execute_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'DEAD_LETTERED', result)
        self.assertEqual(self.monitor()['operation_id'], prior_id)
        self.assertEqual(self.requests, [])


if __name__ == '__main__':
    unittest.main()
