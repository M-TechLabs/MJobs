"""Spec 71-72: a newly verified employer source is enrolled and enumerated once, at once.

Synthetic employer fixture only; no network. The discovery operation must
enroll the source automatically, perform exactly one bounded enumeration of
the advertised current feed during that operation (no scheduler cycle), and
the enumerated jobs must still be present after the store is reopened.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.domains import record_company_domain
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.public_resolution import resolve_public_company
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation

FEED_URL = 'https://employer.example/jobs.json'


class NewSourceImmediateEnumerationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'enumeration.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode('PERSONAL')
        self.store.save_profile(PROFILE)
        self.candidate = {'company_name': 'Example Systems',
                          'company_website': 'https://employer.example/'}
        self.env = {'MJOBS_DATABASE_URL': self.url, 'MJOBS_OPERATION_MODE': 'PERSONAL',
                    'MJOBS_REDIS_URL': 'redis://127.0.0.1:1/0',
                    'MJOBS_OUTPUT_DIR': str(self.root / 'outputs')}

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_verified_new_source_is_enrolled_and_enumerated_once_then_survives_reopen(self):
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

        feed_items = [
            {'id': 'role-1', 'url': 'https://employer.example/jobs/1',
             'title': 'Python Engineer', 'content_text': 'Python work. $90,000 per year.',
             'location': 'Remote - United States'},
            {'id': 'role-2', 'url': 'https://employer.example/jobs/2',
             'title': 'Data Engineer', 'content_text': 'Python and SQL data pipelines.',
             'location': 'Remote - United States'},
        ]
        pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/': '<html>Example Systems<a rel="careers" href="/careers">Careers</a></html>',
            '/careers': ('<html>Example Systems<link rel="alternate" '
                         'type="application/feed+json" href="/jobs.json"></html>'),
        }
        pages['/jobs.json'] = json.dumps({
            'version': 'https://jsonfeed.org/version/1.1', 'items': feed_items,
        })
        for index in (1, 2):
            pages[f'/jobs/{index}'] = '<html>Example Systems posting</html>'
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
                outcome = execute_operation(response.json()['operation_id'])
                self.assertEqual(outcome['status'], 'COMPLETED', outcome)

        # Immediate, bounded enumeration happened inside the discovery operation:
        # the advertised feed was fetched exactly once, and each job page the
        # fixture advertises was fetched exactly once (pinned, not just bounded).
        self.assertEqual(seen.count(FEED_URL), 1, seen)
        for index in (1, 2):
            self.assertEqual(seen.count(f'https://employer.example/jobs/{index}'), 1, seen)

        with self.store.engine.connect() as connection:
            source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == resolved['company_id'])).mappings().one())
            monitors = connection.execute(select(m.company_source_monitoring)).all()
            jobs_before = set(connection.execute(select(m.jobs.c.requisition).where(
                m.jobs.c.company_id == resolved['company_id'])).scalars())
        # Enrollment is automatic and enabled; the scheduler has not run, so no monitor exists yet.
        self.assertTrue(source['discovered_automatically'])
        self.assertTrue(source['enabled'])
        self.assertEqual(source['provider'], 'json_feed')
        self.assertIsNotNone(source['last_success'])
        self.assertEqual(monitors, [])
        self.assertEqual(jobs_before, {'role-1', 'role-2'})

        # Jobs survive a reopened store without any further scheduler or network activity.
        reopened = Store(self.url)
        try:
            with reopened.engine.connect() as connection:
                jobs_after = set(connection.execute(select(m.jobs.c.requisition).where(
                    m.jobs.c.company_id == resolved['company_id'])).scalars())
                reopened_source = dict(connection.execute(select(m.company_sources).where(
                    m.company_sources.c.id == source['id'])).mappings().one())
            self.assertEqual(jobs_after, {'role-1', 'role-2'})
            self.assertTrue(reopened_source['enabled'])
        finally:
            reopened.engine.dispose()


if __name__ == '__main__':
    unittest.main()
