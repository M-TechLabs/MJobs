"""Offline #55/#56 acceptance: aggregator enrollment continues after restart."""
from datetime import datetime, timedelta
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.scheduler import schedule_due_sources, source_due_at
from tests.integration import test_aggregator_bootstrap_worker as contract


class CompanyDiscoveryFinishLineTests(unittest.TestCase):
    def test_aggregator_flywheel_restarts_refreshes_and_respects_disable(self):
        case = contract.AggregatorBootstrapWorkerTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        # An existing unrestricted saved search admits newly learned sources;
        # no user adds the discovered collector to a source allowlist afterward.
        with TestClient(create_app(case.case.store, 'http://127.0.0.1:1', case.output_dir,
                                  'redis://127.0.0.1:1/0', operation_mode='FIXTURE')) as client:
            saved = client.put('/search-profiles', json={
                'id': 'flywheel-monitor', 'profile_id': 'fixture',
                'name': 'Synthetic employer monitoring',
                'source_ids': [], 'enabled': True})
            self.assertEqual(saved.status_code, 200, saved.text)
        # Real intake/worker/enrollment and API readback, with controlled external
        # responses: initial A discovers B/C absent from the aggregator inventory.
        case.test_aggregator_trigger_immediately_imports_employer_only_jobs_through_api_after_reopen()
        case.case.store.engine.dispose()
        store = Store(case.case.url)
        self.addCleanup(store.engine.dispose)
        with store.engine.connect() as connection:
            source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.provider == 'greenhouse')).mappings().one())
            collector = dict(connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == source['collector_source_id'])).mappings().one())
        with TestClient(create_app(store, 'http://127.0.0.1:1', case.output_dir,
                                  'redis://127.0.0.1:1/0', operation_mode='FIXTURE')) as client:
            due = source_due_at(collector) + timedelta(seconds=1)
            scheduled = schedule_due_sources(store, at=due)['scheduled']
            self.assertEqual(len(scheduled), 1, scheduled)
            self.assertEqual(scheduled[0]['source_id'], collector['id'])
            # Durable active-operation coalescing prevents duplicate polls.
            self.assertEqual(schedule_due_sources(store, at=due)['scheduled'], [])
            case.first_party_inventory.append({
                'id': 1004, 'title': 'Python Platform Engineer',
                'content': '<p>Build Python SQL services.</p>',
                'absolute_url': 'https://boards.greenhouse.io/acme/jobs/1004'})

            class CollectionClock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return due.astimezone(tz) if tz else due.replace(tzinfo=None)

            with patch('services.discovery.sources.collect.datetime', CollectionClock), patch(
                    'services.discovery.sources.collect.now', return_value=due.isoformat()), patch(
                    'packages.persistence.store.datetime', CollectionClock), patch(
                    'workers.operations.datetime', CollectionClock):
                result = case._execute(operation_id=scheduled[0]['operation_id'])
            self.assertEqual(result['status'], 'COMPLETED', result)
            response = client.get('/jobs', params={'profile_id': 'fixture'})
            self.assertEqual(response.status_code, 200, response.text)
            jobs = {row['requisition']: row for row in response.json()['jobs']}
            self.assertTrue({'1002', '1003', '1004'} <= jobs.keys())
            self.assertIsNotNone(jobs['1004']['match_score'])
            self.assertIn(source['endpoint'], jobs['1004']['posting_sources'])
            self.assertEqual(store.count('application_attempts'), 0)
            with store.engine.begin() as connection:
                connection.execute(update(m.job_sources).where(
                    m.job_sources.c.id == collector['id']).values(enabled=False))
            self.assertEqual(schedule_due_sources(store, at=due + timedelta(days=1))['scheduled'], [])
