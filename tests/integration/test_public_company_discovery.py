"""Public company discovery identity and worker boundaries, with controlled responses."""
import hashlib
import os
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlsplit
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.public_resolution import resolve_public_company
from services.company_discovery.resolution import resolve_company
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.domains import record_company_domain
from services.company_discovery.sources import set_company_source_enabled
from services.audit_history import list_audit_history
from workers.operations import OperationCancelled
from services.company_discovery.triggers import queue_company_discovery
from tests.integration.test_spine import PROFILE
from workers import tasks as worker_tasks
from workers.tasks import execute_operation


class PublicCompanyDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'public.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode('PERSONAL')
        self.store.save_profile(PROFILE)
        self.store.save_profile({**PROFILE, 'id': 'other', 'name': 'Other Profile',
                                 'email': 'other@example.invalid'})
        self.candidate = {'company_name':'Example Systems','company_website':'https://employer.example/'}
        self.env = {'MJOBS_DATABASE_URL':self.url,'MJOBS_OPERATION_MODE':'PERSONAL',
                    'MJOBS_REDIS_URL':'redis://127.0.0.1:1/0','MJOBS_OUTPUT_DIR':str(self.root/'outputs')}

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _structured_observation_context(self):
        from services.company_discovery.flywheel import MonitoredOperationContext
        from services.company_discovery.sources import upsert_company_job_source
        from workers.dispatch import enqueue_operation
        from workers.operations import claim

        candidate = dict(self.candidate, reason='USER_ADDED_COMPANY')
        resolved = resolve_public_company(self.store, candidate)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                'id': resolved['company_id'], 'name': resolved['name'], 'domain': '',
            })
        record_company_domain(self.store, resolved['company_id'], 'employer.example',
                              'VERIFIED_EXISTING_DOMAIN', ['synthetic independent employer proof'])
        resolved = resolve_public_company(self.store, candidate)
        source = upsert_company_job_source(self.store, company_id=resolved['company_id'],
            provider='structured_html', tenant_identifier=resolved['company_id'],
            career_url='https://employer.example/careers', collection_strategy='PUBLIC_HTML',
            confidence=0.88, enabled=True, discovered_automatically=True,
            last_validation='2026-12-14T00:00:00+00:00', profile_id='fixture')
        params = {
            'candidate': dict(company_name=resolved['name'],
                              company_website=source['career_url']),
            'fetch_mode': 'PUBLIC_HTTPS', 'profile_id': 'fixture',
            'monitoring_source_id': source['id'], 'monitoring_revision': 7,
        }
        operation_id = enqueue_operation(self.store, 'COMPANY_DISCOVER', resolved['company_id'], params)
        operation = claim(self.store, operation_id)
        context = MonitoredOperationContext(operation_id=operation_id, monitoring_revision=7)

        def check():
            with self.store.engine.connect() as connection:
                current = connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id)).mappings().one()
            if (current['state'] != 'RUNNING'
                    or current['attempt_count'] != operation['attempt_count']):
                raise OperationCancelled('Operation attempt changed')

        def guard(connection):
            current = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id).with_for_update()).mappings().one()
            if (current['state'] != 'RUNNING'
                    or current['params'].get('monitoring_source_id') != source['id']
                    or current['params'].get('monitoring_revision') != context.monitoring_revision):
                raise ValueError('DISCOVERY_AUTHORIZATION_CHANGED')
            return {'company_id': resolved['company_id']}

        postings = [{
            'id': 'role-observed',
            'raw_structured_html': {
                'hiringOrganization': {'name': resolved['name'], 'url': 'https://employer.example/'},
                'datePosted': '2026-12-01',
            },
        }]
        return resolved, source, operation, context, check, guard, postings

    def test_structured_employer_observation_deduplicates_same_operation_retry(self):
        from services.company_discovery.flywheel import _record_structured_employer_observations

        resolved, source, operation, context, check, guard, postings = self._structured_observation_context()
        profile_version = self.store.profile('fixture')['version']
        arguments = dict(store=self.store, resolved=resolved, source=source, profile_id='fixture',
            profile_version=profile_version, page_url='https://employer.example/careers',
            verified_origin='https://employer.example/', snapshot_bytes=b'exact synthetic page bytes',
            postings=postings, operation_context=context, enrollment_guard=guard, check=check)
        with self.store.engine.begin() as connection:
            first = _record_structured_employer_observations(connection, **arguments)
        with self.store.engine.begin() as connection:
            retry = _record_structured_employer_observations(connection, **arguments)
        with self.store.engine.connect() as connection:
            events = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == resolved['company_id'],
                m.audit.c.action == 'COMPANY_STRUCTURED_JOB_OBSERVED',
                m.audit.c.payload['operation_id'].as_string() == operation['id'],
                m.audit.c.payload['profile_id'].as_string() == 'fixture')).mappings().all()
        self.assertEqual((first, retry, len(events)), (1, 0, 1))
        observation = events[0]['payload']
        self.assertEqual(observation['operation_id'], operation['id'])
        self.assertEqual(observation['operation_attempt'], operation['attempt_count'])
        self.assertEqual(observation['source_snapshot_sha256'],
                         hashlib.sha256(b'exact synthetic page bytes').hexdigest())
        self.assertEqual(observation['origin'], 'https://employer.example')
        self.assertEqual(observation['hiring_organization_url'], 'https://employer.example/')
        self.assertEqual(observation['date_posted'], '2026-12-01')
        self.assertNotIn('raw_structured_html', observation)

    def test_structured_employer_observation_rejects_stale_attempt(self):
        from services.company_discovery.flywheel import _record_structured_employer_observations

        resolved, source, operation, context, check, guard, postings = self._structured_observation_context()
        profile_version = self.store.profile('fixture')['version']
        arguments = dict(store=self.store, resolved=resolved, source=source, profile_id='fixture',
            profile_version=profile_version, page_url='https://employer.example/careers',
            verified_origin='https://employer.example/', snapshot_bytes=b'exact synthetic page bytes',
            postings=postings, operation_context=context, enrollment_guard=guard, check=check)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation['id']).values(
                    attempt_count=operation['attempt_count'] + 1))
        with self.assertRaises(OperationCancelled):
            with self.store.engine.begin() as connection:
                _record_structured_employer_observations(connection, **arguments)
        with self.store.engine.connect() as connection:
            events = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == resolved['company_id'],
                m.audit.c.action == 'COMPANY_STRUCTURED_JOB_OBSERVED')).all()
        self.assertEqual(events, [])

    def test_structured_employer_observation_rejects_stale_profile_revision(self):
        from services.company_discovery.flywheel import _record_structured_employer_observations

        resolved, source, operation, context, check, guard, postings = self._structured_observation_context()
        old_profile_version = self.store.profile('fixture')['version']
        with self.store.engine.begin() as connection:
            connection.execute(update(m.profiles).where(
                m.profiles.c.id == 'fixture').values(version='stale-profile-revision'))
        arguments = dict(store=self.store, resolved=resolved, source=source, profile_id='fixture',
            profile_version=old_profile_version, page_url='https://employer.example/careers',
            verified_origin='https://employer.example/', snapshot_bytes=b'exact synthetic page bytes',
            postings=postings, operation_context=context, enrollment_guard=guard, check=check)
        with self.store.engine.begin() as connection:
            appended = _record_structured_employer_observations(connection, **arguments)
        with self.store.engine.connect() as connection:
            events = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == resolved['company_id'],
                m.audit.c.action == 'COMPANY_STRUCTURED_JOB_OBSERVED')).all()
        self.assertEqual((appended, events), (0, []))

    def test_structured_employer_observation_rejects_changed_company_identity(self):
        from services.company_discovery.flywheel import _record_structured_employer_observations

        resolved, source, _operation, context, check, guard, postings = self._structured_observation_context()
        profile_version = self.store.profile('fixture')['version']
        with self.store.engine.begin() as connection:
            connection.execute(update(m.companies).where(
                m.companies.c.id == resolved['company_id']).values(name='Renamed Employer'))
        arguments = dict(store=self.store, resolved=resolved, source=source, profile_id='fixture',
            profile_version=profile_version, page_url='https://employer.example/careers',
            verified_origin='https://employer.example/', snapshot_bytes=b'exact synthetic page bytes',
            postings=postings, operation_context=context, enrollment_guard=guard, check=check)
        with self.store.engine.begin() as connection:
            appended = _record_structured_employer_observations(connection, **arguments)
        with self.store.engine.connect() as connection:
            events = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == resolved['company_id'],
                m.audit.c.action == 'COMPANY_STRUCTURED_JOB_OBSERVED')).all()
        self.assertEqual((appended, events), (0, []))

    def test_structured_employer_observation_rejects_changed_source_revision(self):
        from services.company_discovery.flywheel import _record_structured_employer_observations

        resolved, source, _operation, context, check, guard, postings = self._structured_observation_context()
        profile_version = self.store.profile('fixture')['version']
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == source['id']).values(endpoint='https://employer.example/other'))
        arguments = dict(store=self.store, resolved=resolved, source=source, profile_id='fixture',
            profile_version=profile_version, page_url='https://employer.example/careers',
            verified_origin='https://employer.example/', snapshot_bytes=b'exact synthetic page bytes',
            postings=postings, operation_context=context, enrollment_guard=guard, check=check)
        with self.store.engine.begin() as connection:
            appended = _record_structured_employer_observations(connection, **arguments)
        with self.store.engine.connect() as connection:
            events = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == resolved['company_id'],
                m.audit.c.action == 'COMPANY_STRUCTURED_JOB_OBSERVED')).all()
        self.assertEqual((appended, events), (0, []))

    def _run_structured_html_after_feed_status(self, feed_status, *, same_url_redirect=False):
        suffix = str(feed_status)
        domain = f'employer-{suffix}.example'
        company_name = f'Example Systems {suffix}'
        candidate = {'company_name': company_name, 'company_website': f'https://{domain}/',
                     'reason': 'USER_ADDED_COMPANY'}
        resolved = resolve_public_company(self.store, candidate)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                'id': resolved['company_id'], 'name': company_name, 'domain': '',
            })
        record_company_domain(self.store, resolved['company_id'], domain,
                              'VERIFIED_EXISTING_DOMAIN', ['synthetic independent employer proof'])
        posting = {
            '@context': 'https://schema.org', '@type': 'JobPosting',
            'identifier': {'@type': 'PropertyValue', 'value': f'role-{suffix}'},
            'title': f'Python Engineer {suffix}',
            'url': f'https://{domain}/roles/role-{suffix}',
            'potentialAction': {'@type': 'ApplyAction',
                                'target': f'https://{domain}/apply/role-{suffix}'},
            'hiringOrganization': {'@type': 'Organization', 'name': company_name,
                                   'url': f'https://{domain}/'},
        }
        pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/': f'<html>{company_name}<a rel="careers" href="/careers">Careers</a></html>',
            '/careers': ('<html><title>Careers</title><h1>Open jobs</h1>'
                         '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
                         '<script type="application/ld+json">' + json.dumps(posting) + '</script></html>'),
        }
        seen = []
        feed_requests = 0

        def fetch(_client, url, _deadline):
            nonlocal feed_requests
            seen.append(url)
            request = httpx.Request('GET', url)
            if request.url.host != domain:
                raise AssertionError('fixture request escaped verified employer origin')
            if request.url.path == '/jobs.json':
                feed_requests += 1
                if same_url_redirect and feed_requests == 1:
                    return httpx.Response(302, headers={'location': f'https://{domain}/jobs.json'},
                                          request=request)
                return httpx.Response(feed_status, request=request)
            body = pages.get(request.url.path)
            if body is None:
                return httpx.Response(404, request=request)
            return httpx.Response(200, text=body,
                headers={'content-type': 'text/html; charset=utf-8'}, request=request)

        queued = queue_company_discovery(self.store, candidate, 'USER_ADDED_COMPANY',
                                         profile_id='fixture', public=True)
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', fetch):
            result = execute_operation(queued['operation_id'])
        return result, resolved, domain, seen

    def _run_structured_html_after_advertised_feed_outcomes(self, tag, feed_outcomes):
        domain = f'employer-{tag}.example'
        company_name = f'Example Systems {tag}'
        candidate = {'company_name': company_name, 'company_website': f'https://{domain}/',
                     'reason': 'USER_ADDED_COMPANY'}
        resolved = resolve_public_company(self.store, candidate)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                'id': resolved['company_id'], 'name': company_name, 'domain': '',
            })
        record_company_domain(self.store, resolved['company_id'], domain,
                              'VERIFIED_EXISTING_DOMAIN', ['synthetic independent employer proof'])
        posting = {
            '@context': 'https://schema.org', '@type': 'JobPosting',
            'identifier': {'@type': 'PropertyValue', 'value': f'role-{tag}'},
            'title': f'Python Engineer {tag}',
            'url': f'https://{domain}/roles/role-{tag}',
            'potentialAction': {'@type': 'ApplyAction',
                                'target': f'https://{domain}/apply/role-{tag}'},
            'hiringOrganization': {'@type': 'Organization', 'name': company_name,
                                   'url': f'https://{domain}/'},
        }
        links = ''.join(
            f'<link rel="alternate" type="{media_type}" href="{path}">'
            for path, media_type, _status, _redirect in feed_outcomes
        )
        pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/': f'<html>{company_name}<a rel="careers" href="/careers">Careers</a></html>',
            '/careers': ('<html><title>Careers</title><h1>Open jobs</h1>' + links
                         + '<script type="application/ld+json">' + json.dumps(posting) + '</script></html>'),
        }
        feed_requests = {path: 0 for path, _media_type, _status, _redirect in feed_outcomes}
        seen = []

        def fetch(_client, url, _deadline):
            seen.append(url)
            request = httpx.Request('GET', url)
            if request.url.host != domain:
                raise AssertionError('fixture request escaped verified employer origin')
            for path, _media_type, status, redirect_first in feed_outcomes:
                if request.url.path == path:
                    feed_requests[path] += 1
                    if redirect_first and feed_requests[path] == 1:
                        return httpx.Response(302, headers={'location': f'https://{domain}{path}'},
                                              request=request)
                    return httpx.Response(status, request=request)
            body = pages.get(request.url.path)
            if body is None:
                return httpx.Response(404, request=request)
            return httpx.Response(200, text=body,
                headers={'content-type': 'text/html; charset=utf-8'}, request=request)

        queued = queue_company_discovery(self.store, candidate, 'USER_ADDED_COMPANY',
                                         profile_id='fixture', public=True)
        discovery_results = []
        discover_company_source = worker_tasks.discover_company_source

        def capture_discovery_result(*args, **kwargs):
            result = discover_company_source(*args, **kwargs)
            discovery_results.append(result)
            return result

        discovery_call = Mock(side_effect=capture_discovery_result)
        with patch.object(worker_tasks, 'discover_company_source', discovery_call):
            with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', fetch):
                result = execute_operation(queued['operation_id'])
        return result, resolved, domain, seen, feed_requests, discovery_call, discovery_results

    def test_conflicting_feed_id_preflight_records_failure_without_partial_jobs(self):
        first = {'id': 'repeated', 'title': 'First title', 'url': 'https://employer.example/jobs/1'}
        pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/': '<a rel="careers" href="/careers">Careers</a>',
            '/careers': '<link rel="alternate" type="application/feed+json" href="/jobs.json">',
            '/jobs.json': json.dumps({'version': 'https://jsonfeed.org/version/1.1', 'items': [first, dict(first, title='Conflicting title')]}),
        }
        def fetch(client, url, deadline):
            request = httpx.Request('GET', url)
            return httpx.Response(200, text=pages[request.url.path], request=request)
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', fetch):
            queued = queue_company_discovery(self.store, self.candidate, 'USER_ADDED_COMPANY', 'fixture', public=True)
            result = execute_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'DEAD_LETTERED', result)
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == queued['operation_id'])).mappings().one()
        self.assertEqual(operation['state'], 'DEAD_LETTERED')
        self.assertEqual(operation['error'], 'ValueError')
        self.assertIsNotNone(operation['dead_lettered_at'])
        self.assertEqual(self.store.count('canonical_jobs'), 0)
        self.assertEqual(self.store.count('source_application_link_observations'), 0)
        with self.store.engine.connect() as connection:
            observation = connection.execute(select(m.source_quality_observations)).mappings().one()
        self.assertFalse(observation['succeeded'])
        self.assertTrue(observation['available'])
        self.assertEqual(observation['enumerated'], 2)
        self.assertIsNone(observation['accepted'])

    def test_claimed_name_and_tenant_cannot_bind_public_site_to_an_existing_company(self):
        with self.store.engine.begin() as connection:
            upsert(connection,m.companies,{'id':'existing','name':'Example Systems','domain':''})
        resolved=resolve_public_company(self.store,{**self.candidate,'ats_tenant':'claimed'})
        self.assertNotEqual(resolved['company_id'],'existing')
        self.assertEqual(resolved['confidence'],0.45)
        self.assertEqual(resolved['evidence'],['CANDIDATE_DOMAIN_UNVERIFIED'])
        same=resolve_public_company(self.store,{**self.candidate,'company_website':'https://employer.example/about'})
        self.assertEqual(same['company_id'],resolved['company_id'])

    def test_public_worker_imports_feed_without_claiming_verified_identity_or_ats(self):
        seen=[]
        pages={
            '/robots.txt':'User-agent: *\nAllow: /',
            '/':'<html>Example Systems<a rel="careers" href="/careers">Careers</a></html>',
            '/careers':'<html>Example Systems<link rel="alternate" type="application/feed+json" href="/jobs.json"></html>',
            '/jobs.json':'{"version":"https://jsonfeed.org/version/1.1","items":[{"id":"role-1","url":"https://employer.example/jobs/1","title":"Python Engineer","content_text":"Python work. $90,000 per year.","location":"Remote - United States"}]}',
            '/jobs/1':'<script type="application/ld+json">{"@context":"https://schema.org","@type":"JobPosting","identifier":{"@type":"PropertyValue","value":"role-1"},"title":"Python Engineer","url":"https://employer.example/jobs/1"}</script>',
        }
        def fetch(client,url,deadline):
            seen.append(url)
            req=httpx.Request('GET',url)
            content_type='application/json' if req.url.path.endswith('.json') else 'text/html; charset=utf-8'
            return httpx.Response(200,text=pages[req.url.path],headers={'content-type':content_type},request=req)
        with patch.dict(os.environ,self.env), patch.object(PublicCompanyClient,'_request_once',fetch):
            app=create_app(self.store,'http://127.0.0.1:18799',self.root/'outputs',redis_url='redis://127.0.0.1:1/0',operation_mode='PERSONAL')
            with TestClient(app) as client:
                response=client.post('/companies/discovery',json={**self.candidate,'reason':'USER_ADDED_COMPANY','profile_id':'fixture'})
                self.assertEqual(response.status_code,202,response.text)
                operation_id=response.json()['operation_id']
                another_tab=client.post('/companies/discovery',json={**self.candidate,
                    'reason':'USER_ADDED_COMPANY','profile_id':'fixture','request_id':'another-tab'})
                self.assertEqual(another_tab.status_code,202,another_tab.text)
                self.assertEqual(another_tab.json()['operation_id'],operation_id)
                result=execute_operation(operation_id)
                self.assertEqual(result['status'],'COMPLETED',result)
                fetch_count = len(seen)
                self.assertEqual(execute_operation(another_tab.json()['operation_id'])['status'],
                                 'ALREADY_CLAIMED_OR_CAPACITY')
                self.assertEqual(len(seen), fetch_count)
                history=client.get('/profiles/fixture/audit-history').json()['events']
                company_events=[event for event in history if event['type'] in {
                    'COMPANY_DISCOVERED','COMPANY_SOURCE_ENROLLED'}]
                self.assertEqual({event['type'] for event in company_events},
                                 {'COMPANY_DISCOVERED','COMPANY_SOURCE_ENROLLED'})
                self.assertEqual([event['type'] for event in company_events].count('COMPANY_DISCOVERED'),1)
                self.assertEqual([event['type'] for event in company_events].count('COMPANY_SOURCE_ENROLLED'),1)
                self.assertTrue(all(event['subject']=='Example Systems' for event in company_events))
                self.assertNotIn('employer.example',str(company_events))
                view=client.get('/company-sources/view',params={'profile_id':'fixture'}).json()['company_sources']
                self.assertEqual(len(view),1)
                self.assertEqual(view[0]['status'],'COMPANY_SOURCE_REVIEW_REQUIRED')
                link_verification=view[0]['quality']['link_verification']
                self.assertEqual(link_verification['sampled_count'],1)
                self.assertEqual(link_verification['accepted_posting_count'],1)
                self.assertEqual(link_verification['conclusive_sample_count'],1)
                self.assertEqual(link_verification['accurate_sample_count'],1)
                self.assertEqual(link_verification['unknown_sample_count'],0)
                with self.store.engine.connect() as connection:
                    initial=connection.execute(select(m.company_sources)).mappings().one()
                    self.assertFalse(initial['enabled'])
                    source_id=initial['id']
                set_company_source_enabled(self.store,source_id,enabled=True)
                retry=queue_company_discovery(self.store,self.candidate,'USER_ADDED_COMPANY','fixture',public=True,request_id='explicit-rediscovery')
                self.assertEqual(retry['status'],'QUEUED')
                self.assertEqual(execute_operation(retry['operation_id'])['status'],'COMPLETED')
                repeated=list_audit_history(self.store,'fixture')['events']
                repeated_company_events=[event for event in repeated if event['type'] in {
                    'COMPANY_DISCOVERED','COMPANY_SOURCE_ENROLLED'}]
                self.assertEqual({event['type'] for event in repeated_company_events},
                                 {'COMPANY_DISCOVERED','COMPANY_SOURCE_ENROLLED'})
                self.assertEqual(len(repeated_company_events),2)
                self.assertFalse(any(event['type'] in {'COMPANY_DISCOVERED','COMPANY_SOURCE_ENROLLED'}
                                     for event in list_audit_history(self.store,'other')['events']))
        self.assertEqual(self.store.count('canonical_jobs'),1)
        self.assertEqual(self.store.count('company_ats_tenants'),0)
        with self.store.engine.connect() as connection:
            source=connection.execute(select(m.company_sources)).mappings().one()
            self.assertTrue(source['enabled'], 'Explicit enable preference survives rediscovery without verifying identity')
            self.assertEqual(source['confidence'],0.45)
            self.assertTrue(all(not row['verified'] for row in connection.execute(select(m.company_domains)).mappings()))
        self.assertEqual(set(seen),{'https://employer.example'+p for p in pages})
        self.assertGreaterEqual(seen.count('https://employer.example/jobs/1'),1)

    def test_personal_worker_reuses_verified_domain_when_discovery_website_is_omitted(self):
        candidate = {'company_name': 'Example Systems'}
        resolved = resolve_company(self.store, candidate)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                'id': resolved['company_id'], 'name': 'Example Systems', 'domain': '',
            })
        record_company_domain(
            self.store, resolved['company_id'], 'employer.example',
            'FIRST_PARTY_JOB_LINK', ['verified first-party careers posting'],
        )
        seen = []
        pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/': '<html>Example Systems<a rel="careers" href="/careers">Careers</a></html>',
            '/careers': '<html>Example Systems<link rel="alternate" type="application/feed+json" href="/jobs.json"></html>',
            '/jobs.json': '{"version":"https://jsonfeed.org/version/1.1","items":[]}',
        }

        def fetch(client, url, deadline):
            seen.append(url)
            request = httpx.Request('GET', url)
            return httpx.Response(200, text=pages[request.url.path], request=request)

        queued = queue_company_discovery(
            self.store, candidate, 'USER_ADDED_COMPANY', profile_id='fixture', public=True,
        )
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', fetch):
            result = execute_operation(queued['operation_id'])

        self.assertEqual(result['status'], 'COMPLETED', result)
        self.assertTrue(seen)
        self.assertTrue(all(urlsplit(url).scheme == 'https'
                            and urlsplit(url).hostname == 'employer.example'
                            for url in seen))

    def test_verified_structured_html_discovery_refresh_survives_reopen(self):
        from datetime import datetime, timedelta, timezone
        from services.discovery.scheduler import schedule_due_sources
        from services.discovery.search_profiles import save_search_profile

        candidate = dict(self.candidate, reason='USER_ADDED_COMPANY')
        resolved = resolve_public_company(self.store, candidate)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                'id': resolved['company_id'], 'name': 'Example Systems', 'domain': '',
            })
        record_company_domain(self.store, resolved['company_id'], 'employer.example',
                              'VERIFIED_EXISTING_DOMAIN', ['synthetic independent employer proof'])
        save_search_profile(self.store, dict(id='all-sources', profile_id='fixture',
            name='All employer sources', enabled=True, source_ids=[]))

        def posting(identifier, title):
            return {
                '@context': 'https://schema.org', '@type': 'JobPosting',
                'identifier': {'@type': 'PropertyValue', 'value': identifier},
                'title': title, 'url': f'https://employer.example/jobs/{identifier}',
                'potentialAction': {'@type': 'ApplyAction',
                                    'target': f'https://employer.example/apply/{identifier}'},
                'description': f'{title} role. Python engineering.',
                'datePosted': '2026-12-01',
                'hiringOrganization': {'@type': 'Organization', 'name': 'Example Systems',
                                       'url': 'https://employer.example/'},
                'jobLocation': {'@type': 'Place', 'address': {
                    '@type': 'PostalAddress', 'addressLocality': 'Remote',
                    'addressCountry': 'US'}},
            }

        def career_html(postings):
            return ('<html><title>Careers</title><h1>Open jobs</h1>'
                    '<script type="application/ld+json">' + json.dumps(postings) + '</script></html>')

        pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/': '<html>Example Systems<a rel="careers" href="/careers">Careers</a></html>',
            '/careers': career_html([posting('role-1', 'Python Engineer')]),
        }
        seen = []

        def fetch(_client, url, _deadline):
            seen.append(url)
            request = httpx.Request('GET', url)
            body = pages.get(request.url.path)
            if body is None:
                return httpx.Response(404, request=request)
            return httpx.Response(200, text=body,
                headers={'content-type': 'text/html; charset=utf-8'}, request=request)

        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', fetch):
            app = create_app(self.store, 'http://127.0.0.1:18799', self.root / 'outputs',
                             redis_url='redis://127.0.0.1:1/0', operation_mode='PERSONAL')
            with TestClient(app) as client:
                response = client.post('/companies/discovery', json={
                    **candidate, 'profile_id': 'fixture',
                })
                self.assertEqual(response.status_code, 202, response.text)
                discovery_operation_id = response.json()['operation_id']
                outcome = execute_operation(discovery_operation_id)
                self.assertEqual(outcome['status'], 'COMPLETED', outcome)
                before = client.get('/jobs', params={'profile_id': 'fixture'})
                self.assertEqual(before.status_code, 200, before.text)
                self.assertIn('Python Engineer', str(before.json()['jobs']))

        with self.store.engine.connect() as connection:
            source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == resolved['company_id'])).mappings().one())
            self.assertEqual(connection.execute(select(m.company_source_monitoring)).all(), [])
            verified_domains = connection.execute(select(
                m.company_domains.c.domain, m.company_domains.c.verified,
                m.company_domains.c.verification_method).where(
                    m.company_domains.c.company_id == resolved['company_id'],
                    m.company_domains.c.verified.is_(True))).all()
            observations = [dict(row['payload']) for row in connection.execute(select(
                m.audit.c.payload).where(
                    m.audit.c.entity_id == resolved['company_id'],
                    m.audit.c.action == 'COMPANY_STRUCTURED_JOB_OBSERVED',
                    m.audit.c.payload['profile_id'].as_string() == 'fixture')).mappings()]
        self.assertEqual(observations, [])
        self.assertEqual(verified_domains, [('employer.example', True, 'VERIFIED_EXISTING_DOMAIN')])
        self.assertTrue(source['enabled'])
        self.assertTrue(source['discovered_automatically'])
        self.assertEqual(source['provider'], 'structured_html')
        self.assertEqual(source['collection_strategy'], 'PUBLIC_HTML')
        self.assertEqual(source['endpoint'], source['career_url'])
        self.assertIsNone(source['feed_url'])
        self.assertIsNone(source['public_api_url'])
        self.assertIsNotNone(source['last_success'])
        self.assertEqual(self.store.count('company_ats_tenants'), 0)

        pages['/careers'] = career_html([
            posting('role-1', 'Python Engineer'), posting('role-2', 'Data Engineer'),
        ])
        discovered_at = datetime.fromisoformat(source['last_success'].replace('Z', '+00:00'))
        due_at = discovered_at.astimezone(timezone.utc) + timedelta(seconds=3601)
        reopened = Store(self.url)
        try:
            with patch.dict(os.environ, self.env):
                schedule = schedule_due_sources(reopened, at=due_at)
            scheduled = schedule['company_sources']['scheduled']
            self.assertEqual(len(scheduled), 1, schedule)
            self.assertEqual(scheduled[0]['source_id'], source['id'])
            with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', fetch), \
                 TestClient(create_app(reopened, 'http://127.0.0.1:18799', self.root / 'outputs',
                     redis_url='redis://127.0.0.1:1/0', operation_mode='PERSONAL')) as client:
                refreshed = execute_operation(scheduled[0]['operation_id'])
                self.assertEqual(refreshed['status'], 'COMPLETED', refreshed)
        finally:
            reopened.engine.dispose()

        verified = Store(self.url)
        try:
            with verified.engine.connect() as connection:
                current_source = dict(connection.execute(select(m.company_sources).where(
                    m.company_sources.c.id == source['id'])).mappings().one())
                monitor = dict(connection.execute(select(m.company_source_monitoring).where(
                    m.company_source_monitoring.c.source_id == source['id'])).mappings().one())
                jobs = set(connection.execute(select(m.jobs.c.requisition).where(
                    m.jobs.c.company_id == resolved['company_id'])).scalars())
                posting_raw = list(connection.execute(select(m.postings.c.raw).join(
                    m.jobs, m.jobs.c.id == m.postings.c.job_id).where(
                    m.jobs.c.company_id == resolved['company_id'])).scalars())
                route_urls = set(connection.execute(select(m.routes.c.url).where(
                    m.routes.c.company_id == resolved['company_id'])).scalars())
                scoped_observations = [dict(row['payload']) for row in connection.execute(select(
                    m.audit.c.payload).where(
                        m.audit.c.entity_id == resolved['company_id'],
                        m.audit.c.action == 'COMPANY_STRUCTURED_JOB_OBSERVED',
                        m.audit.c.payload['profile_id'].as_string() == 'fixture')).mappings()]
                foreign_profile_observations = connection.execute(select(m.audit.c.id).where(
                    m.audit.c.entity_id == resolved['company_id'],
                    m.audit.c.action == 'COMPANY_STRUCTURED_JOB_OBSERVED',
                    m.audit.c.payload['profile_id'].as_string() == 'other')).all()
            with patch.dict(os.environ, self.env), TestClient(create_app(
                    verified, 'http://127.0.0.1:18799', self.root / 'outputs',
                    redis_url='redis://127.0.0.1:1/0', operation_mode='PERSONAL')) as client:
                after = client.get('/jobs', params={'profile_id': 'fixture'})
            self.assertEqual(current_source['provider'], 'structured_html')
            self.assertEqual(current_source['collection_strategy'], 'PUBLIC_HTML')
            self.assertEqual(current_source['endpoint'], current_source['career_url'])
            self.assertEqual(monitor['status'], 'HEALTHY')
            self.assertEqual(jobs, {'role-1', 'role-2'})
            self.assertTrue(all('raw_structured_html' in raw and
                                raw['raw_structured_html']['hiringOrganization']['name'] == 'Example Systems'
                                for raw in posting_raw))
            self.assertEqual(route_urls, {
                'https://employer.example/apply/role-1',
                'https://employer.example/apply/role-2',
            })
            self.assertEqual(scoped_observations, [])
            self.assertEqual(foreign_profile_observations, [])
            self.assertEqual({raw['raw_structured_html']['url'] for raw in posting_raw}, {
                'https://employer.example/jobs/role-1',
                'https://employer.example/jobs/role-2',
            })
            self.assertEqual(after.status_code, 200, after.text)
            self.assertTrue({'Python Engineer', 'Data Engineer'} <=
                            {job['title'] for job in after.json()['jobs']})
        finally:
            verified.engine.dispose()
        self.assertTrue(all(urlsplit(url).scheme == 'https' and
                            urlsplit(url).hostname == 'employer.example' for url in seen))
        self.assertFalse(any(urlsplit(url).path in {'/jobs/role-1', '/jobs/role-2'} for url in seen))

    def test_structured_html_fallback_after_advertised_feed_404_or_410(self):
        for status in (404, 410):
            with self.subTest(feed_status=status):
                result, resolved, domain, seen = self._run_structured_html_after_feed_status(status)
                self.assertEqual(result['status'], 'COMPLETED', result)
                with self.store.engine.connect() as connection:
                    source = connection.execute(select(m.company_sources).where(
                        m.company_sources.c.company_id == resolved['company_id'])).mappings().one()
                    requisitions = set(connection.execute(select(m.jobs.c.requisition).where(
                        m.jobs.c.company_id == resolved['company_id'])).scalars())
                    routes = set(connection.execute(select(m.routes.c.url).where(
                        m.routes.c.company_id == resolved['company_id'])).scalars())
                self.assertEqual(source['provider'], 'structured_html')
                self.assertEqual(source['collection_strategy'], 'PUBLIC_HTML')
                self.assertEqual(source['endpoint'], source['career_url'])
                self.assertEqual(requisitions, {f'role-{status}'})
                self.assertEqual(routes, {f'https://{domain}/apply/role-{status}'})
                self.assertEqual(seen.count(f'https://{domain}/jobs.json'), 1)
                self.assertNotIn(f'https://{domain}/roles/role-{status}', seen)

    def test_structured_html_does_not_bypass_forbidden_advertised_feed(self):
        result, resolved, domain, seen = self._run_structured_html_after_feed_status(403)
        self.assertNotEqual(result['status'], 'COMPLETED', result)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.company_sources.c.id).where(
                m.company_sources.c.company_id == resolved['company_id'])).all(), [])
            self.assertEqual(connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.company_id == resolved['company_id'])).all(), [])
            self.assertEqual(connection.execute(select(m.routes.c.id).where(
                m.routes.c.company_id == resolved['company_id'])).all(), [])
        self.assertEqual(seen.count(f'https://{domain}/jobs.json'), 1)
        self.assertNotIn(f'https://{domain}/roles/role-403', seen)

    def test_structured_html_rejects_same_url_redirect_loop_without_second_fetch(self):
        result, resolved, domain, seen = self._run_structured_html_after_feed_status(
            404, same_url_redirect=True)
        self.assertNotEqual(result['status'], 'COMPLETED', result)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.company_sources.c.id).where(
                m.company_sources.c.company_id == resolved['company_id'])).all(), [])
            self.assertEqual(connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.company_id == resolved['company_id'])).all(), [])
            self.assertEqual(connection.execute(select(m.routes.c.id).where(
                m.routes.c.company_id == resolved['company_id'])).all(), [])
        self.assertEqual(seen.count(f'https://{domain}/jobs.json'), 1)
        self.assertNotIn(f'https://{domain}/roles/role-404', seen)

    def test_multiple_advertised_gone_feeds_allow_one_structured_html_fallback(self):
        for first, second in ((404, 404), (404, 410), (410, 404), (410, 410)):
            tag = f'multi-{first}-{second}'
            with self.subTest(feed_statuses=(first, second)):
                feeds = (
                    ('/jobs.json', 'application/feed+json', first, False),
                    ('/jobs.atom', 'application/atom+xml', second, False),
                )
                result, resolved, domain, seen, feed_requests, discovery_call, discovery_results = \
                    self._run_structured_html_after_advertised_feed_outcomes(tag, feeds)
                self.assertEqual(result['status'], 'COMPLETED', result)
                with self.store.engine.connect() as connection:
                    sources = list(connection.execute(select(m.company_sources).where(
                        m.company_sources.c.company_id == resolved['company_id'])).mappings())
                    requisitions = set(connection.execute(select(m.jobs.c.requisition).where(
                        m.jobs.c.company_id == resolved['company_id'])).scalars())
                    routes = set(connection.execute(select(m.routes.c.url).where(
                        m.routes.c.company_id == resolved['company_id'])).scalars())
                self.assertEqual(len(sources), 1)
                source = sources[0]
                self.assertEqual(source['provider'], 'structured_html')
                self.assertEqual(source['collection_strategy'], 'PUBLIC_HTML')
                self.assertEqual(source['endpoint'], source['career_url'])
                self.assertEqual(source['career_url'], f'https://{domain}/careers')
                self.assertEqual(requisitions, {f'role-{tag}'})
                self.assertEqual(routes, {f'https://{domain}/apply/role-{tag}'})
                self.assertEqual(feed_requests, {'/jobs.json': 1, '/jobs.atom': 1})
                self.assertEqual(discovery_call.call_count, 1,
                                 f'expected one discovery call, got {discovery_call.call_count}')
                self.assertEqual(len(discovery_results), 1,
                                 f'expected one discovery result, got {discovery_results!r}')
                self.assertEqual(discovery_results[0]['feed_errors'], [
                    {'feed_index': 1, 'strategy': 'PUBLIC_JSON', 'error_code': 'HTTP_STATUS_ERROR'},
                    {'feed_index': 2, 'strategy': 'RSS', 'error_code': 'HTTP_STATUS_ERROR'},
                ])
                self.assertEqual(seen, [
                    f'https://{domain}/robots.txt',
                    f'https://{domain}/',
                    f'https://{domain}/careers',
                    f'https://{domain}/jobs.json',
                    f'https://{domain}/jobs.atom',
                ])
                self.assertNotIn(f'https://{domain}/roles/role-{tag}', seen)

    def test_mixed_advertised_feed_outcomes_forbid_structured_html_fallback(self):
        cases = (
            ('mixed-404-403', (
                ('/jobs.json', 'application/feed+json', 404, False),
                ('/jobs.atom', 'application/atom+xml', 403, False),
            )),
            ('mixed-410-429', (
                ('/jobs.json', 'application/feed+json', 410, False),
                ('/jobs.atom', 'application/atom+xml', 429, False),
            )),
            ('mixed-404-redirect', (
                ('/jobs.json', 'application/feed+json', 404, False),
                ('/jobs.atom', 'application/atom+xml', 404, True),
            )),
        )
        for tag, feeds in cases:
            with self.subTest(case=tag):
                result, resolved, domain, seen, feed_requests, discovery_call, _discovery_results = \
                    self._run_structured_html_after_advertised_feed_outcomes(tag, feeds)
                self.assertNotEqual(result['status'], 'COMPLETED', result)
                self.assertEqual(discovery_call.call_count, 1,
                                 f'expected one discovery call, got {discovery_call.call_count}')
                with self.store.engine.connect() as connection:
                    self.assertEqual(connection.execute(select(m.company_sources.c.id).where(
                        m.company_sources.c.company_id == resolved['company_id'])).all(), [])
                    self.assertEqual(connection.execute(select(m.jobs.c.id).where(
                        m.jobs.c.company_id == resolved['company_id'])).all(), [])
                    self.assertEqual(connection.execute(select(m.routes.c.id).where(
                        m.routes.c.company_id == resolved['company_id'])).all(), [])
                self.assertEqual(feed_requests, {
                    '/jobs.json': 1,
                    '/jobs.atom': 1,
                })
                self.assertNotIn(f'https://{domain}/roles/role-{tag}', seen)
                self.assertFalse(any('/apply/' in url for url in seen))

    def test_structured_html_rejects_detail_only_posting_without_application_route(self):
        candidate = dict(self.candidate, reason='USER_ADDED_COMPANY')
        resolved = resolve_public_company(self.store, candidate)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                'id': resolved['company_id'], 'name': 'Example Systems', 'domain': '',
            })
        record_company_domain(self.store, resolved['company_id'], 'employer.example',
                              'VERIFIED_EXISTING_DOMAIN', ['synthetic independent employer proof'])
        posting = {
            '@context': 'https://schema.org', '@type': 'JobPosting',
            'identifier': {'@type': 'PropertyValue', 'value': 'other-role'},
            'title': 'Python Engineer', 'url': 'https://employer.example/jobs/other-role',
            'hiringOrganization': {'@type': 'Organization', 'name': 'Example Systems',
                                   'url': 'https://employer.example/'},
        }
        pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/': '<html>Example Systems<a rel="careers" href="/careers">Careers</a></html>',
            '/careers': ('<html><title>Careers</title><h1>Open jobs</h1>'
                         '<script type="application/ld+json">' + json.dumps(posting) + '</script>'),
        }
        seen = []

        def fetch(_client, url, _deadline):
            seen.append(url)
            request = httpx.Request('GET', url)
            body = pages.get(request.url.path)
            if body is None:
                return httpx.Response(404, request=request)
            return httpx.Response(200, text=body,
                headers={'content-type': 'text/html; charset=utf-8'}, request=request)

        queued = queue_company_discovery(self.store, candidate, 'USER_ADDED_COMPANY',
                                         profile_id='fixture', public=True)
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', fetch):
            result = execute_operation(queued['operation_id'])
        self.assertNotEqual(result['status'], 'COMPLETED', result)
        self.assertEqual(self.store.count('company_job_sources'), 0)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.company_sources.c.id)).all(), [])
        self.assertEqual(self.store.count('canonical_jobs'), 0)
        self.assertTrue(all(urlsplit(url).scheme == 'https' and
                            urlsplit(url).hostname == 'employer.example' for url in seen))

    def test_structured_html_rejects_mismatched_hiring_organization(self):
        candidate = dict(self.candidate, reason='USER_ADDED_COMPANY')
        resolved = resolve_public_company(self.store, candidate)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                'id': resolved['company_id'], 'name': 'Example Systems', 'domain': '',
            })
        record_company_domain(self.store, resolved['company_id'], 'employer.example',
                              'VERIFIED_EXISTING_DOMAIN', ['synthetic independent employer proof'])
        posting = {
            '@context': 'https://schema.org', '@type': 'JobPosting',
            'identifier': {'@type': 'PropertyValue', 'value': 'foreign-role'},
            'title': 'Python Engineer', 'url': 'https://employer.example/jobs/foreign-role',
            'potentialAction': {'@type': 'ApplyAction',
                                'target': 'https://employer.example/apply/foreign-role'},
            'hiringOrganization': {'@type': 'Organization', 'name': 'Other Employer',
                                   'url': 'https://employer.example/'},
        }
        pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/': '<html>Example Systems<a rel="careers" href="/careers">Careers</a></html>',
            '/careers': ('<html><title>Careers</title><h1>Open jobs</h1>'
                         '<script type="application/ld+json">' + json.dumps(posting) + '</script>'),
        }
        seen = []

        def fetch(_client, url, _deadline):
            seen.append(url)
            request = httpx.Request('GET', url)
            body = pages.get(request.url.path)
            if body is None:
                return httpx.Response(404, request=request)
            return httpx.Response(200, text=body,
                headers={'content-type': 'text/html; charset=utf-8'}, request=request)

        queued = queue_company_discovery(self.store, candidate, 'USER_ADDED_COMPANY',
                                         profile_id='fixture', public=True)
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', fetch):
            result = execute_operation(queued['operation_id'])
        self.assertNotEqual(result['status'], 'COMPLETED', result)
        self.assertEqual(self.store.count('company_job_sources'), 0)
        self.assertEqual(self.store.count('canonical_jobs'), 0)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == resolved['company_id'],
                m.audit.c.action == 'COMPANY_STRUCTURED_JOB_OBSERVED')).all(), [])
        self.assertTrue(all(urlsplit(url).scheme == 'https' and
                            urlsplit(url).hostname == 'employer.example' for url in seen))

    def test_structured_html_rejects_foreign_hiring_organization_url(self):
        candidate = dict(self.candidate, reason='USER_ADDED_COMPANY')
        resolved = resolve_public_company(self.store, candidate)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                'id': resolved['company_id'], 'name': 'Example Systems', 'domain': '',
            })
        record_company_domain(self.store, resolved['company_id'], 'employer.example',
                              'VERIFIED_EXISTING_DOMAIN', ['synthetic independent employer proof'])
        posting = {
            '@context': 'https://schema.org', '@type': 'JobPosting',
            'identifier': {'@type': 'PropertyValue', 'value': 'foreign-org-url'},
            'title': 'Python Engineer', 'url': 'https://employer.example/jobs/foreign-org-url',
            'potentialAction': {'@type': 'ApplyAction',
                                'target': 'https://employer.example/apply/foreign-org-url'},
            'hiringOrganization': {'@type': 'Organization', 'name': 'Example Systems',
                                   'url': 'https://foreign.example/'},
        }
        pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/': '<html>Example Systems<a rel="careers" href="/careers">Careers</a></html>',
            '/careers': ('<html><title>Careers</title><h1>Open jobs</h1>'
                         '<script type="application/ld+json">' + json.dumps(posting) + '</script>'),
        }
        def fetch(_client, url, _deadline):
            request = httpx.Request('GET', url)
            body = pages.get(request.url.path)
            if body is None:
                return httpx.Response(404, request=request)
            return httpx.Response(200, text=body,
                headers={'content-type': 'text/html; charset=utf-8'}, request=request)

        queued = queue_company_discovery(self.store, candidate, 'USER_ADDED_COMPANY',
                                         profile_id='fixture', public=True)
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', fetch):
            result = execute_operation(queued['operation_id'])
        self.assertNotEqual(result['status'], 'COMPLETED', result)
        self.assertEqual(self.store.count('company_job_sources'), 0)
        self.assertEqual(self.store.count('canonical_jobs'), 0)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == resolved['company_id'],
                m.audit.c.action == 'COMPANY_STRUCTURED_JOB_OBSERVED')).all(), [])

    def test_sitemap_feed_precedes_inline_structured_html_fallback(self):
        candidate = dict(self.candidate, reason='USER_ADDED_COMPANY')
        resolved = resolve_public_company(self.store, candidate)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                'id': resolved['company_id'], 'name': 'Example Systems', 'domain': '',
            })
        record_company_domain(self.store, resolved['company_id'], 'employer.example',
                              'VERIFIED_EXISTING_DOMAIN', ['synthetic independent employer proof'])
        posting = {
            '@context': 'https://schema.org', '@type': 'JobPosting',
            'identifier': {'@type': 'PropertyValue', 'value': 'inline-role'},
            'title': 'Inline Engineer', 'url': 'https://employer.example/roles/inline-role',
            'potentialAction': {'@type': 'ApplyAction',
                                'target': 'https://employer.example/apply/inline-role'},
            'hiringOrganization': {'@type': 'Organization', 'name': 'Example Systems',
                                   'url': 'https://employer.example/'},
        }
        pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/': ('<html><title>Careers at Example Systems</title><h1>Open jobs</h1>'
                 '<link rel="sitemap" href="/sitemap.xml">'
                 '<script type="application/ld+json">' + json.dumps(posting) + '</script></html>'),
            '/sitemap.xml': ('<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                             '<url><loc>https://employer.example/careers/jobs</loc></url></urlset>'),
            '/careers/jobs': ('<html><title>Jobs</title><h1>Open jobs</h1>'
                              '<link rel="alternate" type="application/feed+json" href="/jobs.json"></html>'),
            '/jobs.json': json.dumps({'version': 'https://jsonfeed.org/version/1.1', 'items': [{
                'id': 'sitemap-role', 'title': 'Sitemap Engineer',
                'url': 'https://employer.example/roles/sitemap-role', 'content_text': 'Sitemap job',
            }]}),
        }
        seen = []

        def fetch(_client, url, _deadline):
            seen.append(url)
            request = httpx.Request('GET', url)
            body = pages.get(request.url.path)
            if body is None:
                return httpx.Response(404, request=request)
            content_type = ('application/json' if request.url.path.endswith('.json') else
                            'application/xml' if request.url.path.endswith('.xml') else 'text/html; charset=utf-8')
            return httpx.Response(200, text=body, headers={'content-type': content_type}, request=request)

        queued = queue_company_discovery(self.store, candidate, 'USER_ADDED_COMPANY',
                                         profile_id='fixture', public=True)
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', fetch):
            result = execute_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'COMPLETED', result)
        with self.store.engine.connect() as connection:
            source = connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == resolved['company_id'])).mappings().one()
            jobs = connection.execute(select(m.jobs.c.title)).all()
        self.assertEqual(source['provider'], 'json_feed')
        self.assertEqual(source['endpoint'], 'https://employer.example/jobs.json')
        self.assertEqual({job[0] for job in jobs}, {'Sitemap Engineer'})
        self.assertIn('https://employer.example/sitemap.xml', seen)
        self.assertIn('https://employer.example/careers/jobs', seen)
        self.assertNotIn('https://employer.example/roles/inline-role', seen)

    def test_supported_linked_feed_precedes_homepage_structured_html_fallback(self):
        candidate = dict(self.candidate, reason='USER_ADDED_COMPANY')
        resolved = resolve_public_company(self.store, candidate)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                'id': resolved['company_id'], 'name': 'Example Systems', 'domain': '',
            })
        record_company_domain(self.store, resolved['company_id'], 'employer.example',
                              'VERIFIED_EXISTING_DOMAIN', ['synthetic independent employer proof'])
        posting = {
            '@context': 'https://schema.org', '@type': 'JobPosting',
            'identifier': {'@type': 'PropertyValue', 'value': 'detail-only-role'},
            'title': 'Python Engineer', 'url': 'https://employer.example/jobs/detail-only-role',
            'potentialAction': {'@type': 'ApplyAction',
                                'target': 'https://employer.example/apply/detail-only-role'},
            'hiringOrganization': {'@type': 'Organization', 'name': 'Example Systems',
                                   'url': 'https://employer.example/'},
        }
        pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/': ('<html>Example Systems<a rel="careers" href="/careers">Careers</a>'
                 '<script type="application/ld+json">' + json.dumps(posting) + '</script></html>'),
            '/careers': ('<html>Example Systems<link rel="alternate" type="application/feed+json" '
                         'href="/jobs.json"></html>'),
            '/jobs.json': json.dumps({'version': 'https://jsonfeed.org/version/1.1', 'items': [{
                'id': 'feed-role', 'title': 'Data Engineer',
                'url': 'https://employer.example/jobs/feed-role', 'content_text': 'Data work',
            }]}),
        }
        seen = []

        def fetch(_client, url, _deadline):
            seen.append(url)
            request = httpx.Request('GET', url)
            body = pages.get(request.url.path)
            if body is None:
                return httpx.Response(404, request=request)
            content_type = 'application/json' if request.url.path.endswith('.json') else 'text/html; charset=utf-8'
            return httpx.Response(200, text=body, headers={'content-type': content_type}, request=request)

        queued = queue_company_discovery(self.store, candidate, 'USER_ADDED_COMPANY',
                                         profile_id='fixture', public=True)
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', fetch):
            result = execute_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'COMPLETED', result)
        with self.store.engine.connect() as connection:
            source = connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == resolved['company_id'])).mappings().one()
            jobs = connection.execute(select(m.jobs)).mappings().all()
        self.assertEqual(source['provider'], 'json_feed')
        self.assertEqual(source['endpoint'], 'https://employer.example/jobs.json')
        self.assertEqual({job['title'] for job in jobs}, {'Data Engineer'})
        self.assertNotIn('https://employer.example/jobs/detail-only-role', seen)

    def test_verified_feed_discovery_auto_monitors_and_refresh_survives_reopen(self):
        from datetime import datetime, timedelta, timezone
        from services.discovery.scheduler import schedule_due_sources
        from services.discovery.search_profiles import save_search_profile

        candidate = dict(self.candidate, reason='USER_ADDED_COMPANY')
        resolved = resolve_public_company(self.store, candidate)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                'id': resolved['company_id'], 'name': 'Example Systems', 'domain': '',
            })
        record_company_domain(self.store, resolved['company_id'], 'employer.example',
                              'VERIFIED_EXISTING_DOMAIN', ['synthetic independent employer proof'])
        save_search_profile(self.store, dict(id='all-sources', profile_id='fixture',
            name='All employer sources', enabled=True, source_ids=[]))

        feed_items = [{
            'id': 'role-1', 'url': 'https://employer.example/jobs/1',
            'title': 'Python Engineer', 'content_text': 'Python work. $90,000 per year.',
            'location': 'Remote - United States',
        }]
        pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/': '<html>Example Systems<a rel="careers" href="/careers">Careers</a></html>',
            '/careers': '<html>Example Systems<link rel="alternate" type="application/feed+json" href="/jobs.json"></html>',
            '/jobs/1': '<script type="application/ld+json">' + json.dumps({
                '@context': 'https://schema.org', '@type': 'JobPosting',
                'identifier': {'@type': 'PropertyValue', 'value': 'role-1'},
                'title': 'Python Engineer', 'url': 'https://employer.example/jobs/1',
            }) + '</script>',
            '/jobs/2': '<script type="application/ld+json">' + json.dumps({
                '@context': 'https://schema.org', '@type': 'JobPosting',
                'identifier': {'@type': 'PropertyValue', 'value': 'role-2'},
                'title': 'Data Engineer', 'url': 'https://employer.example/jobs/2',
            }) + '</script>',
        }
        pages['/jobs.json'] = json.dumps({
            'version': 'https://jsonfeed.org/version/1.1', 'items': feed_items,
        })
        seen = []

        def fetch(_client, url, _deadline):
            seen.append(url)
            request = httpx.Request('GET', url)
            body = pages.get(request.url.path)
            if body is None:
                return httpx.Response(404, request=request)
            content_type = ('application/json' if request.url.path.endswith('.json')
                            else 'text/html; charset=utf-8')
            return httpx.Response(200, text=body,
                                  headers={'content-type': content_type}, request=request)

        with patch.dict(os.environ, self.env), \
             patch.object(PublicCompanyClient, '_request_once', fetch):
            app = create_app(self.store, 'http://127.0.0.1:18799', self.root / 'outputs',
                             redis_url='redis://127.0.0.1:1/0', operation_mode='PERSONAL')
            with TestClient(app) as client:
                response = client.post('/companies/discovery', json={
                    **candidate, 'profile_id': 'fixture',
                })
                self.assertEqual(response.status_code, 202, response.text)
                discovery_operation_id = response.json()['operation_id']
                outcome = execute_operation(discovery_operation_id)
                self.assertEqual(outcome['status'], 'COMPLETED', outcome)

        with self.store.engine.connect() as connection:
            source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == resolved['company_id'])).mappings().one())
            self.assertEqual(connection.execute(select(m.company_source_monitoring)).all(), [])
        self.assertTrue(source['discovered_automatically'])
        self.assertTrue(source['enabled'], 'Verified feed discovery should enable the source automatically')
        self.assertEqual(source['provider'], 'json_feed')
        self.assertEqual(source['collection_strategy'], 'PUBLIC_JSON')
        self.assertIsNotNone(source['last_success'])

        # A reopened store and ordinary scheduler create the verified-domain monitor.
        feed_items.append({
            'id': 'role-2', 'url': 'https://employer.example/jobs/2',
            'title': 'Data Engineer', 'content_text': 'Python and SQL data pipelines.',
            'location': 'Remote - United States',
        })
        pages['/jobs.json'] = json.dumps({
            'version': 'https://jsonfeed.org/version/1.1', 'items': feed_items,
        })
        discovered_at = datetime.fromisoformat(source['last_success'].replace('Z', '+00:00'))
        due_at = discovered_at.astimezone(timezone.utc) + timedelta(seconds=3601)
        reopened = Store(self.url)
        try:
            with patch.dict(os.environ, self.env):
                schedule = schedule_due_sources(reopened, at=due_at)
            company_scheduled = schedule['company_sources']['scheduled']
            self.assertEqual(len(company_scheduled), 1, schedule)
            self.assertEqual(company_scheduled[0]['source_id'], source['id'])
            with reopened.engine.connect() as connection:
                monitor_before = dict(connection.execute(
                    select(m.company_source_monitoring)).mappings().one())
            self.assertEqual(monitor_before['status'], 'SCHEDULED')
            self.assertEqual(monitor_before['authorization'], 'VERIFIED_DOMAIN')
            with patch.dict(os.environ, self.env), TestClient(create_app(
                    reopened, 'http://127.0.0.1:18799', self.root / 'outputs',
                    redis_url='redis://127.0.0.1:1/0', operation_mode='PERSONAL')) as client:
                before_response = client.get('/jobs', params={'profile_id': 'fixture'})
            self.assertEqual(before_response.status_code, 200, before_response.text)
            before_jobs = {str(job['requisition']) for job in before_response.json()['jobs']}
            self.assertIn('role-1', before_jobs)
            self.assertNotIn('role-2', before_jobs)

            with patch.dict(os.environ, self.env), \
                 patch.object(PublicCompanyClient, '_request_once', fetch):
                refresh = execute_operation(company_scheduled[0]['operation_id'])
            self.assertEqual(refresh['status'], 'COMPLETED', refresh)

            verified = Store(self.url)
            try:
                with verified.engine.connect() as connection:
                    monitor = dict(connection.execute(select(m.company_source_monitoring).where(
                        m.company_source_monitoring.c.source_id == source['id'])).mappings().one())
                    current_source = dict(connection.execute(select(m.company_sources).where(
                        m.company_sources.c.id == source['id'])).mappings().one())
                    jobs = list(connection.execute(select(m.jobs.c.requisition).where(
                        m.jobs.c.company_id == resolved['company_id'])).scalars())
                    refreshed = connection.execute(select(m.audit.c.payload).where(
                        m.audit.c.entity_id == source['id'],
                        m.audit.c.action == 'COMPANY_SOURCE_REFRESHED')).mappings().one()
                with patch.dict(os.environ, self.env), TestClient(create_app(
                        verified, 'http://127.0.0.1:18799', self.root / 'outputs',
                        redis_url='redis://127.0.0.1:1/0', operation_mode='PERSONAL')) as client:
                    after_response = client.get('/jobs', params={'profile_id': 'fixture'})
                self.assertEqual(monitor['status'], 'HEALTHY')
                self.assertEqual(monitor['completed_operation_id'], company_scheduled[0]['operation_id'])
                self.assertTrue(monitor['next_due'])
                self.assertIsNotNone(current_source['last_success'])
                next_due = datetime.fromisoformat(monitor['next_due'].replace('Z', '+00:00'))
                last_success = datetime.fromisoformat(current_source['last_success'].replace('Z', '+00:00'))
                self.assertGreater(next_due, last_success)
                self.assertEqual(set(jobs), {'role-1', 'role-2'})
                self.assertEqual(refreshed['payload']['company_source_id'], source['id'])
                self.assertEqual(refreshed['payload']['operation_id'], company_scheduled[0]['operation_id'])
                self.assertEqual(after_response.status_code, 200, after_response.text)
                after_jobs = {str(job['requisition']) for job in after_response.json()['jobs']}
                self.assertTrue({'role-1', 'role-2'} <= after_jobs)
            finally:
                verified.engine.dispose()
        finally:
            reopened.engine.dispose()
        self.assertIn('https://employer.example/jobs.json', seen)
        self.assertIn('https://employer.example/jobs/2', seen)

    def test_stale_fixture_operation_remains_blocked_in_personal_mode(self):
        with patch.dict(os.environ,self.env):
            queued=queue_company_discovery(self.store,self.candidate,'USER_ADDED_COMPANY',
                                           profile_id='fixture')
            with patch.object(PublicCompanyClient,'get',side_effect=AssertionError('No egress allowed')):
                result=execute_operation(queued['operation_id'])
        self.assertEqual(result['error_category'],'FIXTURE_OPERATION_DISABLED')

    def test_production_page_cannot_promote_mock_ats_markup(self):
        pages={'/robots.txt':'User-agent: *\nAllow: /','/':'Example Systems<a rel="careers" href="/careers">Careers</a>',
               '/sitemap.xml':'<urlset/>',
               '/careers':'<a data-provider="mock-ats" data-tenant="fake" href="/fake">Jobs</a>'}
        # The public discovery policy also checks its bounded same-origin
        # fallback routes before rejecting unsupported mock-only ATS markup.
        pages.update({path: 'Example Systems' for path in (
            '/jobs', '/careers/jobs', '/jobs/search', '/work-with-us', '/join-us',
            '/join-our-team', '/employment', '/opportunities')})
        def fetch(client,url,deadline):
            req=httpx.Request('GET',url)
            return httpx.Response(200,text=pages[req.url.path],request=req)
        with patch.dict(os.environ,self.env),patch.object(PublicCompanyClient,'_request_once',fetch):
            queued=queue_company_discovery(self.store,self.candidate,'USER_ADDED_COMPANY',
                                           profile_id='fixture',public=True)
            result=execute_operation(queued['operation_id'])
        self.assertEqual(result['status'],'BLOCKED',result)
        self.assertEqual(self.store.count('company_job_sources'),0)
        self.assertEqual(self.store.count('company_ats_tenants'),0)
        self.assertFalse(any(event['type'] in {'COMPANY_DISCOVERED','COMPANY_SOURCE_ENROLLED'}
                             for event in list_audit_history(self.store,'fixture')['events']))

    def test_verified_domain_is_required_for_existing_company_binding_and_ties_need_review(self):
        with self.store.engine.begin() as connection:
            for name in ('verified','second'):
                upsert(connection,m.companies,{'id':name,'name':name,'domain':''})
        record_company_domain(self.store,'verified','employer.example','FIRST_PARTY_JOB_LINK',['Independent employer job evidence'])
        self.assertEqual(resolve_public_company(self.store,self.candidate)['company_id'],'verified')
        record_company_domain(self.store,'second','employer.example','FIRST_PARTY_JOB_LINK',['Conflicting evidence'])
        with self.assertRaisesRegex(Exception,'COMPANY_IDENTITY_REVIEW_REQUIRED'):
            resolve_public_company(self.store,self.candidate)

    def test_invalid_public_target_rejected_by_api_without_queue_or_network(self):
        with patch.dict(os.environ,self.env):
            app=create_app(self.store,'http://127.0.0.1:18799',self.root/'outputs',redis_url='redis://127.0.0.1:1/0',operation_mode='PERSONAL')
            with TestClient(app) as client, patch('socket.getaddrinfo',side_effect=AssertionError('API must not perform DNS')):
                for target in ('http://employer.example/','https://localhost/','https://employer.example:8443/','https://user:secret@employer.example/'):
                    response=client.post('/companies/discovery',json={**self.candidate,'company_website':target,'reason':'USER_ADDED_COMPANY','profile_id':'fixture'})
                    self.assertEqual(response.status_code,422,response.text)
                    self.assertIn('URL_NOT_ALLOWED',response.text)
                    self.assertNotIn('missing',response.text)
        self.assertEqual(self.store.count(m.operations.name),0)

    def test_robots_denial_and_cancellation_are_distinct_durable_states(self):
        def deny(client,url,deadline):
            return httpx.Response(200,text='User-agent: *\nDisallow: /',request=httpx.Request('GET',url))
        with patch.dict(os.environ,self.env),patch.object(PublicCompanyClient,'_request_once',deny):
            queued=queue_company_discovery(self.store,self.candidate,'USER_ADDED_COMPANY',
                                           profile_id='fixture',public=True)
            result=execute_operation(queued['operation_id'])
            self.assertEqual(result['status'],'BLOCKED')
            self.assertEqual(result['error_category'],'ROBOTS_DENIED')
            with self.store.engine.begin() as connection:
                connection.execute(m.operations.update().where(m.operations.c.id==queued['operation_id']).values(state='QUEUED'))
            with patch('workers.tasks.check_cancelled',side_effect=OperationCancelled()):
                result=execute_operation(queued['operation_id'])
            self.assertEqual(result['status'],'CANCELLED')
            self.assertEqual(self.store.count('canonical_jobs'),0)

    def test_explicit_retry_is_fresh_but_replayed_request_stays_idempotent(self):
        first=queue_company_discovery(self.store,self.candidate,'USER_ADDED_COMPANY',public=True,request_id='first')
        replay=queue_company_discovery(self.store,self.candidate,'USER_ADDED_COMPANY',public=True,request_id='first')
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id==first['operation_id'])
                .values(state='DEAD_LETTERED'))
        retry=queue_company_discovery(self.store,self.candidate,'USER_ADDED_COMPANY',public=True,request_id='second')
        self.assertEqual(first['operation_id'],replay['operation_id'])
        self.assertNotEqual(first['operation_id'],retry['operation_id'])

if __name__=='__main__':unittest.main()
