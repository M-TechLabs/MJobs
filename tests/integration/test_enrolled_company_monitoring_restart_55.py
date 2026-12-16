"""MJ-REQ-054 (#55): enrolled company monitoring survives Store reopen.

Offline SQLite proof only. The employer feed is served by an in-process fake
fetch; no network, Redis, Docker, provider, browser, or canonical-store writes
outside the local temporary database are used. The scheduler entry point is
``schedule_due_sources``, which delegates company sources to the monitoring
scheduler. Each cadence step is driven by the persisted ``next_due`` value.
"""
import copy
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.monitoring import configure_monitoring, source_version
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.sources import list_company_source_view, upsert_company_job_source
from services.discovery.scheduler import schedule_due_sources
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


POLL_INTERVAL = 3600
FEED_VERSION = 'https://jsonfeed.org/version/1.1'
JOB_ONE = {'id': 'one', 'title': 'Python Engineer', 'content_text': 'Python SQL',
           'url': 'https://employer.example/jobs/one'}
JOB_TWO = {'id': 'two', 'title': 'Data Engineer', 'content_text': 'SQL ETL',
           'url': 'https://employer.example/jobs/two'}


class EnrolledCompanyMonitoringRestartTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mjobs-enrolled-monitor-55-')
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'monitor.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode('PERSONAL')
        self.store.save_profile(copy.deepcopy(PROFILE))
        save_search_profile(self.store, dict(id='all', profile_id='fixture', name='All sources', source_ids=[]))
        # Matches the public resolver's origin-derived company identity.
        self.company = identity('public-company-origin', 'https://employer.example')
        with self.store.engine.begin() as c:
            upsert(c, m.companies, dict(id=self.company, name='Synthetic Employer', domain=''))
        self.source = upsert_company_job_source(
            self.store, company_id=self.company, provider='json_feed',
            tenant_identifier=self.company, career_url='https://employer.example/careers',
            public_api_url='https://employer.example/jobs.json', collection_strategy='PUBLIC_JSON',
            enabled=True, discovered_automatically=True, confidence=.45)
        self.env = dict(MJOBS_DATABASE_URL=self.url, MJOBS_OPERATION_MODE='PERSONAL',
                        MJOBS_REDIS_URL='redis://127.0.0.1:1/0', MJOBS_OUTPUT_DIR=str(self.root / 'out'))
        self.seen = []
        self.feed_items = [copy.deepcopy(JOB_ONE)]
        self.pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/': '<a rel="careers" href="/careers">Careers</a>',
            '/careers': '<link rel="alternate" type="application/feed+json" href="/jobs.json">',
            '/jobs/one': '<html>No structured identity</html>',
            '/jobs/two': '<html>No structured identity</html>',
        }
        self.t0 = datetime.now(timezone.utc)

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def fetch(self, url, deadline):
        self.seen.append(url)
        request = httpx.Request('GET', url)
        if request.url.path == '/jobs.json':
            body = json.dumps({'version': FEED_VERSION, 'items': copy.deepcopy(self.feed_items)})
        else:
            body = self.pages[request.url.path]
        return httpx.Response(200, text=body, request=request)

    def feed_fetches(self):
        return sum(1 for url in self.seen if url.endswith('/jobs.json'))

    def reopen(self):
        self.store.engine.dispose()
        self.store = Store(self.url)
        return self.store

    def monitor(self):
        with self.store.engine.connect() as c:
            return dict(c.execute(select(m.company_source_monitoring)).mappings().one())

    def company_scheduled(self, tick):
        return [row for row in tick['company_sources']['scheduled'] if row['source_id'] == self.source['id']]

    def run_operation(self, operation_id):
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', self.fetch):
            return execute_operation(operation_id)

    def test_enrolled_monitor_repeats_on_cadence_and_persists_new_jobs_across_reopen(self):
        configure_monitoring(self.store, self.source['id'], source_version(self.source), 0, POLL_INTERVAL)
        self.assertEqual(self.store.count('canonical_jobs'), 0)

        # Persist the scheduled trigger, then reopen before the operation runs.
        # The enrollment stamps next_due at configure time, so the first tick must follow it.
        self.t0 = datetime.now(timezone.utc)
        first_tick = schedule_due_sources(self.store, at=self.t0)
        first_scheduled = self.company_scheduled(first_tick)
        self.assertEqual(len(first_scheduled), 1, first_tick)
        first_operation = first_scheduled[0]['operation_id']
        self.reopen()
        self.assertEqual(self.monitor()['operation_id'], first_operation)
        self.assertEqual(self.monitor()['status'], 'SCHEDULED')

        first = self.run_operation(first_operation)
        self.assertEqual(first['status'], 'COMPLETED', first)
        self.assertEqual(self.feed_fetches(), 1)
        self.assertEqual(self.store.count('canonical_jobs'), 1)
        first_monitor = self.monitor()
        self.assertEqual(first_monitor['status'], 'HEALTHY')
        self.assertEqual(first_monitor['completed_operation_id'], first_operation)
        due = datetime.fromisoformat(first_monitor['next_due'])
        self.assertGreaterEqual(due - self.t0, timedelta(seconds=POLL_INTERVAL - 1))

        # Cadence: nothing is enqueued or fetched before the persisted due time.
        self.seen.clear()
        early_tick = schedule_due_sources(self.store, at=due - timedelta(seconds=1))
        self.assertEqual(self.company_scheduled(early_tick), [], early_tick)
        self.assertEqual(self.feed_fetches(), 0)
        self.reopen()
        self.assertEqual(self.company_scheduled(schedule_due_sources(self.store, at=due - timedelta(seconds=1))), [])
        self.assertEqual(self.feed_fetches(), 0)

        # A new employer job appears; the due tick after reopen fetches once.
        self.feed_items = [copy.deepcopy(JOB_ONE), copy.deepcopy(JOB_TWO)]
        second_tick = schedule_due_sources(self.store, at=due)
        second_scheduled = self.company_scheduled(second_tick)
        self.assertEqual(len(second_scheduled), 1, second_tick)
        second_operation = second_scheduled[0]['operation_id']
        self.assertNotEqual(second_operation, first_operation)
        self.reopen()
        self.seen.clear()
        second = self.run_operation(second_operation)
        self.assertEqual(second['status'], 'COMPLETED', second)
        self.assertEqual(self.feed_fetches(), 1)
        self.assertEqual(self.store.count('canonical_jobs'), 2)
        self.assertEqual(self.store.count('job_postings'), 2)
        second_monitor = self.monitor()
        self.assertEqual(second_monitor['completed_operation_id'], second_operation)
        self.assertEqual(second_monitor['last_collection_new_postings'], 1)
        self.assertEqual(second_monitor['last_collection_duplicates'], 0)

        with self.store.engine.connect() as c:
            receipt = next(
                row['payload'] for row in c.execute(select(m.audit).where(
                    m.audit.c.entity_id == self.source['id'],
                    m.audit.c.action == 'COMPANY_SOURCE_REFRESHED',
                )).mappings()
                if row['payload'].get('operation_id') == second_operation)
        self.assertEqual(receipt['jobs_enumerated'], 2)
        self.assertEqual((receipt['new_postings'], receipt['duplicates']), (1, 0))

        # Durable after another reopen: the newest view and job set agree.
        self.reopen()
        view = list_company_source_view(self.store)[0]['monitoring']
        self.assertEqual((view['new_postings'], view['duplicates']), (1, 0))
        self.assertEqual(self.store.count('canonical_jobs'), 2)
        self.assertEqual(self.monitor()['completed_operation_id'], second_operation)


if __name__ == '__main__':
    unittest.main()
