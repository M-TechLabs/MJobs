"""Synthetic board-source revalidation and changed provider/tenant/feed/parser tests."""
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
    configure_monitoring, queue_verify, schedule_company_sources,
    source_version, supported_source,
)
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.sources import register_ats_tenant, upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from services.discovery.sources.lever import endpoint as lever_endpoint
from tests.integration.test_spine import PROFILE
from tests.unit.test_lever_source import posting as lever_posting
from workers.tasks import execute_operation


class BoardSourceRevalidationBase(unittest.TestCase):
    employer_host = 'boards-monitored.example'
    career_path = '/careers'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'board-revalidation.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode('PERSONAL')
        self.store.save_profile(copy.deepcopy(PROFILE))
        save_search_profile(self.store, dict(
            id='all-sources', profile_id='fixture', name='All sources', source_ids=[]))
        self.company = identity('board-monitored-employer', 'https://' + self.employer_host)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, dict(
                id=self.company, name='Board Monitored Employer', domain=''))
        record_company_domain(self.store, self.company, self.employer_host,
            'FIRST_PARTY_JOB_LINK', ['Synthetic verified employer board authority'])
        record_company_domain(self.store, self.company, 'lever-board.example',
            'FIRST_PARTY_JOB_LINK', ['Synthetic verified Lever employer board authority'])
        self.env = dict(
            MJOBS_DATABASE_URL=self.url,
            MJOBS_OPERATION_MODE='PERSONAL',
            MJOBS_REDIS_URL='redis://127.0.0.1:1/0',
            MJOBS_OUTPUT_DIR=str(self.root / 'out'),
        )
        self.requests = []

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def create_greenhouse_source(self, tenant='monitored-board', *, career_host=None):
        host = career_host or self.employer_host
        return self._create_source(
            provider='greenhouse', tenant=tenant,
            career_url=f'https://{host}{self.career_path}',
            endpoint=f'https://boards-api.greenhouse.io/v1/boards/{tenant}/jobs')

    def create_lever_source(self, region='global', site='monitored-lever'):
        tenant = f'{region}:{site}'
        return self._create_source(
            provider='lever', tenant=tenant,
            career_url='https://lever-board.example' + self.career_path,
            endpoint=lever_endpoint(tenant))

    def _create_source(self, *, provider, tenant, career_url, endpoint):
        collector_id = configure_source(self.store, tenant, provider=provider)
        tenant_row = register_ats_tenant(self.store, self.company, provider=provider,
            tenant_identifier=tenant, confidence=.99,
            evidence=['Synthetic verified official employer board'])
        source = upsert_company_job_source(
            self.store,
            company_id=self.company,
            provider=provider,
            tenant_identifier=tenant,
            career_url=career_url,
            public_api_url=endpoint,
            collection_strategy='API',
            enabled=True,
            discovered_automatically=True,
            confidence=.99,
            ats_tenant_id=tenant_row['id'],
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == source['id']).values(
                    collector_source_id=collector_id))
            row = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source['id'])).mappings().one())
        self.assertTrue(supported_source(row))
        return row

    def schedule(self, source_id):
        result = schedule_company_sources(self.store)
        row = next((item for item in result['scheduled'] if item['source_id'] == source_id), None)
        self.assertIsNotNone(row, result)
        return row['operation_id']

    def execute(self, operation_id, pages):
        def fetch(url, _deadline):
            self.requests.append(url)
            request = httpx.Request('GET', url)
            page = pages(request)
            if isinstance(page, httpx.Response):
                page.request = request
                return page
            return httpx.Response(200, text=page, request=request,
                headers={'content-type': 'application/json' if url.startswith(
                    ('https://boards-api.greenhouse.io/', 'https://api.lever.co/')) else 'text/html'})

        with patch.dict(os.environ, self.env), patch(
                'services.company_discovery.public_client.PublicCompanyClient._request_once',
                side_effect=fetch):
            return execute_operation(operation_id)

    def monitor(self, source_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == source_id)).mappings().one())

    def persisted_source(self, source_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source_id)).mappings().one())

    @staticmethod
    def snapshot(source):
        return {key: source[key] for key in (
            'id', 'company_id', 'provider', 'tenant', 'endpoint', 'career_url',
            'collection_strategy', 'enabled', 'collector_source_id')}

    def assert_queued_without_retargeting(self, result, source, error_code):
        self.assertEqual(result['status'], 'BLOCKED', result)
        monitor = self.monitor(source['id'])
        self.assertEqual(monitor['status'], 'REDISCOVERY_REQUIRED')
        self.assertEqual(monitor['last_error'], error_code)
        self.assertIsNotNone(monitor['rediscovery_operation_id'])
        with self.store.engine.connect() as connection:
            persisted = self.persisted_source(source['id'])
            rediscovery = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == monitor['rediscovery_operation_id'])).mappings().one())
        self.assertEqual(self.snapshot(persisted), self.snapshot(source))
        self.assertEqual(rediscovery['state'], 'QUEUED')
        self.assertEqual(rediscovery['params']['trigger_reason'], 'KNOWN_SOURCE_BROKEN')
        self.assertEqual(self.store.count('canonical_jobs'), 0)
        self.assertEqual(self.store.count('job_postings'), 0)


class BoardSourceRevalidationTests(BoardSourceRevalidationBase):
    def greenhouse_pages(self, *, career_markup=None, payload=None, endpoint_response=None):
        payload = payload if payload is not None else {'jobs': [self.greenhouse_job()]}

        def pages(request):
            if request.url.path == '/robots.txt':
                return 'User-agent: *\nAllow: /'
            if request.url.host == self.employer_host and request.url.path == self.career_path:
                return career_markup if career_markup is not None else (
                    '<a href="https://job-boards.greenhouse.io/monitored-board">Open jobs</a>')
            if request.url.host == 'boards-api.greenhouse.io' and request.url.path == (
                    '/v1/boards/monitored-board/jobs'):
                if endpoint_response is not None:
                    return endpoint_response
                return json.dumps(payload)
            self.fail(f'Unexpected board revalidation request: {request.url}')
        return pages

    @staticmethod
    def greenhouse_job(*, identifier=101, tenant='monitored-board'):
        return {
            'id': identifier,
            'title': 'Python Engineer',
            'content': '<p>Python services role.</p>',
            'location': {'name': 'Remote'},
            'absolute_url': f'https://job-boards.greenhouse.io/{tenant}/jobs/{identifier}',
        }

    def test_healthy_board_revalidation_auto_configures_and_preserves_source(self):
        source = self.create_greenhouse_source()
        operation_id = self.schedule(source['id'])
        monitor_before = self.monitor(source['id'])
        self.assertEqual(monitor_before['authorization'], 'VERIFIED_DOMAIN')

        result = self.execute(operation_id, self.greenhouse_pages())

        self.assertEqual(result['status'], 'COMPLETED', result)
        monitor = self.monitor(source['id'])
        self.assertEqual(monitor['status'], 'HEALTHY')
        self.assertIsNone(monitor['last_error'])
        self.assertEqual(monitor['failure_count'], 0)
        self.assertEqual(monitor['completed_operation_id'], operation_id)
        self.assertGreaterEqual(monitor['last_collection_duration_ms'], 0)
        persisted = self.persisted_source(source['id'])
        self.assertEqual(self.snapshot(persisted), self.snapshot(source))
        self.assertIsNotNone(persisted['last_validation'])
        self.assertEqual(self.store.count('canonical_jobs'), 0)
        self.assertEqual(self.store.count('job_postings'), 0)
        self.assertIn('https://' + self.employer_host + '/careers', self.requests)
        self.assertIn('https://boards-api.greenhouse.io/v1/boards/monitored-board/jobs', self.requests)
        with self.store.engine.connect() as connection:
            receipt = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == source['id'],
                m.audit.c.action == 'COMPANY_SOURCE_REFRESHED').order_by(
                    m.audit.c.timestamp.desc()).limit(1)).scalar_one()
        self.assertTrue(receipt['revalidation'])
        self.assertIsNone(receipt['jobs_enumerated'])
        self.assertEqual(receipt['operation_id'], operation_id)

    def test_changed_provider_on_career_page_queues_rediscovery(self):
        source = self.create_greenhouse_source()
        operation_id = self.schedule(source['id'])
        pages = self.greenhouse_pages(career_markup=(
            '<a href="https://jobs.lever.co/monitored-board">Now on Lever</a>'))

        result = self.execute(operation_id, pages)

        self.assert_queued_without_retargeting(result, source, 'MONITOR_ATS_PROVIDER_CHANGED')
        self.assertNotIn('https://boards-api.greenhouse.io/v1/boards/monitored-board/jobs',
                         self.requests)

    def test_changed_tenant_on_career_page_queues_rediscovery(self):
        source = self.create_greenhouse_source()
        operation_id = self.schedule(source['id'])
        pages = self.greenhouse_pages(career_markup=(
            '<a href="https://job-boards.greenhouse.io/moved-board">Careers</a>'))

        result = self.execute(operation_id, pages)

        self.assert_queued_without_retargeting(result, source, 'MONITOR_ATS_TENANT_CHANGED')

    def test_changed_provider_api_shape_queues_rediscovery(self):
        source = self.create_greenhouse_source()
        operation_id = self.schedule(source['id'])
        pages = self.greenhouse_pages(payload=[lever_posting(site='moved-provider')])

        result = self.execute(operation_id, pages)

        self.assert_queued_without_retargeting(result, source, 'MONITOR_ATS_PROVIDER_CHANGED')
        self.assertIn('https://boards-api.greenhouse.io/v1/boards/monitored-board/jobs',
                      self.requests)

    def test_changed_tenant_in_api_payload_queues_rediscovery(self):
        source = self.create_greenhouse_source()
        operation_id = self.schedule(source['id'])
        pages = self.greenhouse_pages(payload={
            'jobs': [self.greenhouse_job(tenant='foreign-board')]})

        result = self.execute(operation_id, pages)

        self.assert_queued_without_retargeting(result, source, 'MONITOR_ATS_TENANT_CHANGED')

    def test_changed_feed_endpoint_redirect_queues_rediscovery(self):
        source = self.create_greenhouse_source()
        operation_id = self.schedule(source['id'])

        def pages(request):
            if request.url.path == '/robots.txt':
                return 'User-agent: *\nAllow: /'
            if request.url.host == self.employer_host and request.url.path == self.career_path:
                return '<a href="https://job-boards.greenhouse.io/monitored-board">Open jobs</a>'
            if request.url.host == 'boards-api.greenhouse.io' and request.url.path == (
                    '/v1/boards/monitored-board/jobs'):
                return httpx.Response(301, headers={
                    'location': '/v1/boards/monitored-board/jobs-v2'})
            if request.url.host == 'boards-api.greenhouse.io' and request.url.path == (
                    '/v1/boards/monitored-board/jobs-v2'):
                return json.dumps({'jobs': [self.greenhouse_job()]})
            self.fail(f'Unexpected board revalidation request: {request.url}')

        result = self.execute(operation_id, pages)

        self.assert_queued_without_retargeting(result, source, 'MONITOR_FEED_CHANGED')

    def test_missing_feed_endpoint_queues_rediscovery(self):
        source = self.create_greenhouse_source()
        operation_id = self.schedule(source['id'])
        pages = self.greenhouse_pages(endpoint_response=httpx.Response(404))

        result = self.execute(operation_id, pages)

        self.assert_queued_without_retargeting(result, source, 'MONITOR_FEED_CHANGED')

    def test_changed_parser_payload_queues_rediscovery(self):
        source = self.create_greenhouse_source()
        operation_id = self.schedule(source['id'])
        pages = self.greenhouse_pages(payload={'changed': True})

        result = self.execute(operation_id, pages)

        self.assert_queued_without_retargeting(result, source, 'MONITOR_ATS_PARSER_CHANGED')

    def test_invalid_json_parser_change_queues_rediscovery(self):
        source = self.create_greenhouse_source()
        operation_id = self.schedule(source['id'])
        pages = self.greenhouse_pages(endpoint_response='{not-json')

        result = self.execute(operation_id, pages)

        self.assert_queued_without_retargeting(result, source, 'MONITOR_ATS_PARSER_CHANGED')

    def test_lever_board_revalidates_and_detects_changed_tenant(self):
        source = self.create_lever_source()
        operation_id = self.schedule(source['id'])
        job = lever_posting(site='monitored-lever')

        def pages(request):
            if request.url.path == '/robots.txt':
                return 'User-agent: *\nAllow: /'
            if request.url.host == 'lever-board.example' and request.url.path == self.career_path:
                return '<a href="https://jobs.lever.co/monitored-lever">Open jobs</a>'
            if request.url.host == 'api.lever.co' and request.url.path == (
                    '/v0/postings/monitored-lever'):
                return json.dumps([job])
            self.fail(f'Unexpected Lever revalidation request: {request.url}')

        healthy = self.execute(operation_id, pages)

        self.assertEqual(healthy['status'], 'COMPLETED', healthy)
        self.assertEqual(self.monitor(source['id'])['status'], 'HEALTHY')
        self.assertEqual(self.store.count('canonical_jobs'), 0)

        # A fresh source whose Lever API now marks postings with a foreign
        # regional tenant is queued for rediscovery without retargeting.
        other = self.create_lever_source(site='second-lever')
        second_operation = self.schedule(other['id'])

        def moved_pages(request):
            if request.url.path == '/robots.txt':
                return 'User-agent: *\nAllow: /'
            if request.url.host == 'lever-board.example' and request.url.path == self.career_path:
                return '<a href="https://jobs.lever.co/second-lever">Open jobs</a>'
            if request.url.host == 'api.lever.co' and request.url.path == (
                    '/v0/postings/second-lever'):
                return json.dumps([lever_posting(site='foreign-site')])
            self.fail(f'Unexpected Lever revalidation request: {request.url}')

        result = self.execute(second_operation, moved_pages)

        self.assert_queued_without_retargeting(result, other, 'MONITOR_ATS_TENANT_CHANGED')


class BoardSourceVerificationTests(BoardSourceRevalidationBase):
    def setUp(self):
        super().setUp()
        self.source = self.create_greenhouse_source()
        with self.store.engine.begin() as connection:
            record_company_source_enrolled(connection, 'fixture', self.company, self.source['id'])
        configure_monitoring(self.store, self.source['id'], source_version(self.source), 0, 3600)

    def verify(self, request_id):
        return queue_verify(self.store, self.source['id'], 'fixture',
            source_version(self.source), 1, request_id)

    def test_board_verify_reports_available_without_health_mutation(self):
        monitor_before = self.monitor(self.source['id'])
        queued = self.verify('board-verify-ok')

        def pages(request):
            if request.url.path == '/robots.txt':
                return 'User-agent: *\nAllow: /'
            if request.url.host == self.employer_host and request.url.path == self.career_path:
                return '<a href="https://job-boards.greenhouse.io/monitored-board">Open jobs</a>'
            if request.url.host == 'boards-api.greenhouse.io' and request.url.path == (
                    '/v1/boards/monitored-board/jobs'):
                return json.dumps({'jobs': [BoardSourceRevalidationTests.greenhouse_job()]})
            self.fail(f'Unexpected board verify request: {request.url}')

        result = self.execute(queued['operation_id'], pages)

        self.assertEqual(result['status'], 'COMPLETED', result)
        with self.store.engine.connect() as connection:
            saved = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.source['id'],
                m.audit.c.action == 'COMPANY_SOURCE_VERIFIED')).scalar_one()
        self.assertEqual(saved['result'], 'ENDPOINT_AVAILABLE')
        monitor_after = self.monitor(self.source['id'])
        self.assertEqual(monitor_after['status'], monitor_before['status'])
        self.assertEqual(monitor_after['operation_id'], monitor_before['operation_id'])
        self.assertEqual(self.store.count('canonical_jobs'), 0)

    def test_board_verify_reports_changed_provider_reason(self):
        queued = self.verify('board-verify-changed')

        def pages(request):
            if request.url.path == '/robots.txt':
                return 'User-agent: *\nAllow: /'
            if request.url.host == self.employer_host and request.url.path == self.career_path:
                return '<a href="https://jobs.lever.co/monitored-board">Now on Lever</a>'
            self.fail(f'Unexpected board verify request: {request.url}')

        result = self.execute(queued['operation_id'], pages)

        self.assertEqual(result['status'], 'COMPLETED', result)
        with self.store.engine.connect() as connection:
            saved = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.source['id'],
                m.audit.c.action == 'COMPANY_SOURCE_VERIFIED')).scalar_one()
        self.assertEqual(saved['failure_reason'], 'MONITOR_ATS_PROVIDER_CHANGED')


if __name__ == '__main__':
    unittest.main()
