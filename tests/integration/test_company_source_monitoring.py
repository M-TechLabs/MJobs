import copy
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from packages.persistence import models as m
from packages.persistence.store import Store, identity, now, upsert
from services.company_discovery.sources import list_company_source_view, upsert_company_job_source
from services.company_discovery.domains import record_company_domain
from services.company_discovery.public_client import HTTPStatusError, PublicCompanyClient, PublicFetchError
from services.company_discovery.monitoring import (
    _monotonic_elapsed_ms, configure_monitoring, source_version, schedule_company_sources, queue_refresh,
)
from services.discovery.company_feed import import_company_feed_jobs
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE
from workers.operations import OperationCancelled
from workers.tasks import execute_operation


class CompanySourceMonitoringTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'monitor.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode('PERSONAL')
        self.store.save_profile(copy.deepcopy(PROFILE))
        save_search_profile(self.store, dict(id='all', profile_id='fixture', name='All sources', source_ids=[]))
        self.company = identity('public-company-origin', 'https://employer.example')
        with self.store.engine.begin() as c:
            upsert(c, m.companies, dict(id=self.company, name='Employer', domain=''))
        self.source = upsert_company_job_source(self.store, company_id=self.company, provider='json_feed',
            tenant_identifier=self.company, career_url='https://employer.example/careers',
            public_api_url='https://employer.example/jobs.json', collection_strategy='PUBLIC_JSON',
            enabled=True, discovered_automatically=True, confidence=.45)
        self.env = dict(MJOBS_DATABASE_URL=self.store.url, MJOBS_OPERATION_MODE='PERSONAL',
                        MJOBS_REDIS_URL='redis://127.0.0.1:1/0', MJOBS_OUTPUT_DIR=str(self.root / 'out'))
        self.seen = []
        self.pages = {'/robots.txt':'User-agent: *\nAllow: /',
            '/':'<a rel="careers" href="/careers">Careers</a>',
            '/careers':'<link rel="alternate" type="application/feed+json" href="/jobs.json">',
            '/jobs.json':json.dumps({'version':'https://jsonfeed.org/version/1.1','items':[
                {'id':'one','title':'Python Engineer','content_text':'Python SQL', 'url':'https://employer.example/jobs/one'}]}),
            '/jobs/one':'<html>No structured identity</html>'}

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def fetch(self, url, deadline):
        self.seen.append(url)
        request = httpx.Request('GET', url)
        return httpx.Response(200, text=self.pages[request.url.path], request=request)

    def configure(self):
        return configure_monitoring(self.store, self.source['id'], source_version(self.source), 0, 3600)

    def monitor(self):
        with self.store.engine.connect() as c:
            return dict(c.execute(select(m.company_source_monitoring)).mappings().one())

    @staticmethod
    def _operation_failure_reason(result):
        failure = result.get('failure') if isinstance(result, dict) else None
        code = (failure.get('code') if isinstance(failure, dict) else None) or (
            result.get('error_category') if isinstance(result, dict) else None
        )
        category = failure.get('category') if isinstance(failure, dict) else None
        status = result.get('status') if isinstance(result, dict) else None
        return f"status={status!r}, code={code!r}, category={category!r}"

    def test_legacy_enabled_flag_does_not_authorize_but_explicit_review_schedules_and_imports(self):
        self.assertEqual(schedule_company_sources(self.store)['scheduled'], [])
        self.assertEqual(self.store.count('company_source_monitoring'), 0)
        self.configure()
        scheduled = schedule_company_sources(self.store)['scheduled']
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(schedule_company_sources(self.store)['scheduled'], [])
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', self.fetch):
            result = execute_operation(scheduled[0]['operation_id'])
        self.assertEqual(result['status'], 'COMPLETED', result)
        self.assertEqual(self.store.count('canonical_jobs'), 1)
        self.assertEqual(self.monitor()['status'], 'HEALTHY')
        self.assertEqual(self.monitor()['completed_operation_id'], result['operation_id'])
        view = list_company_source_view(self.store)[0]
        with self.store.engine.connect() as connection:
            declaration = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.action=='COMPANY_FEED_IMPORT_COMPLETE')).scalar_one()['source_capabilities']
        self.assertEqual(view['capabilities'], declaration)
        self.assertTrue(declaration['discovery'])
        self.assertFalse(declaration['direct_application'])
        self.assertFalse(declaration['application_status'])
        self.assertEqual(schedule_company_sources(self.store)['scheduled'], [])

    def test_verified_source_auto_enrolls_but_revocation_blocks_before_get(self):
        domain = record_company_domain(self.store, self.company, 'employer.example',
            'VERIFIED_EXISTING_DOMAIN', ['Independent employer record'])
        queued = schedule_company_sources(self.store)['scheduled'][0]
        with self.store.engine.begin() as c:
            c.execute(update(m.company_domains).where(m.company_domains.c.id == domain['id']).values(verified=False))
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, 'get', side_effect=AssertionError('revoked')):
            result = execute_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'BLOCKED')
        self.assertEqual(self.monitor()['status'], 'BLOCKED')
        self.assertEqual(schedule_company_sources(self.store)['scheduled'], [])

    def test_cannot_review_unverified_origin_into_another_company(self):
        with self.store.engine.begin() as c:
            upsert(c, m.companies, dict(id='other', name='Other', domain=''))
            c.execute(update(m.company_sources).where(m.company_sources.c.id == self.source['id']).values(company_id='other', tenant='other'))
            source = dict(c.execute(select(m.company_sources)).mappings().one())
        with self.assertRaisesRegex(ValueError, 'IDENTITY'):
            configure_monitoring(self.store, source['id'], source_version(source), 0, 3600)
        self.assertEqual(self.store.count('company_source_monitoring'), 0)

    def test_changed_career_feed_queues_rediscovery_without_import_or_retarget(self):
        self.configure()
        queued = queue_refresh(self.store, self.source['id'], 'fixture')
        self.pages['/careers'] = '<link rel="alternate" type="application/feed+json" href="/changed.json">'
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', self.fetch):
            result = execute_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'BLOCKED')
        self.assertEqual(self.store.count('canonical_jobs'), 0)
        monitor = self.monitor()
        self.assertEqual(monitor['status'], 'REDISCOVERY_REQUIRED')
        self.assertIsNotNone(monitor['rediscovery_operation_id'])
        self.assertNotIn('https://employer.example/changed.json', self.seen)
        with self.store.engine.connect() as c:
            self.assertEqual(c.execute(select(m.company_sources.c.endpoint)).scalar_one(), self.source['endpoint'])

    def test_transport_transient_retries_are_capped_and_survive_store_reopen(self):
        self.configure()

        def fail_feed(url, deadline):
            if httpx.URL(url).path == '/jobs.json':
                raise PublicFetchError('TRANSPORT_TRANSIENT')
            return self.fetch(url, deadline)

        for failures in (1, 2, 3):
            current = self.monitor()
            due = (datetime.fromisoformat(current['next_due']) + timedelta(seconds=1)
                   if current['next_due'] else datetime.now(timezone.utc))
            if failures > 1:
                early = schedule_company_sources(self.store, at=due - timedelta(seconds=2))
                self.assertEqual(early['scheduled'], [])
            scheduled = schedule_company_sources(self.store, at=due)['scheduled']
            self.assertEqual(len(scheduled), 1)
            with patch.dict(os.environ, self.env), patch.object(
                    PublicCompanyClient, '_request_once', side_effect=fail_feed):
                execute_operation(scheduled[0]['operation_id'])

            current = self.monitor()
            self.assertEqual(current['failure_count'], failures)
            self.assertEqual(current['last_error'], 'TRANSPORT_TRANSIENT')
            self.assertEqual(current['status'], 'FAILED' if failures == 3 else 'IDLE')
            if failures < 3:
                self.assertIsNone(current['rediscovery_operation_id'])

            self.store.engine.dispose()
            self.store = Store(self.store.url)
            reopened = self.monitor()
            self.assertEqual(reopened['failure_count'], failures)
            self.assertEqual(reopened['last_error'], 'TRANSPORT_TRANSIENT')
            self.assertEqual(reopened['status'], 'FAILED' if failures == 3 else 'IDLE')

        rediscovery_id = self.monitor()['rediscovery_operation_id']
        self.assertIsNotNone(rediscovery_id)
        with self.store.engine.connect() as connection:
            rediscovery = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == rediscovery_id)).mappings().one())
        self.assertEqual(rediscovery['kind'], 'COMPANY_DISCOVER')
        self.assertEqual(rediscovery['state'], 'QUEUED')
        self.assertEqual(rediscovery['params']['trigger_reason'], 'KNOWN_SOURCE_BROKEN')
        capped = schedule_company_sources(self.store, at=datetime.fromisoformat(
            self.monitor()['next_due']) + timedelta(seconds=1))
        self.assertEqual(capped['scheduled'], [])

    def test_retryable_failures_degrade_then_stop_until_successful_manual_recovery(self):
        self.configure()
        def fail_feed(url, deadline):
            if httpx.URL(url).path == '/jobs.json':
                raise HTTPStatusError(503)
            return self.fetch(url, deadline)

        initial = schedule_company_sources(self.store)['scheduled']
        self.assertEqual(len(initial), 1)
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, '_request_once', self.fetch):
            self.assertEqual(execute_operation(initial[0]['operation_id'])['status'], 'COMPLETED')
        self.assertEqual(self.monitor()['status'], 'HEALTHY')

        for failures in (1, 2, 3):
            current = self.monitor()
            due = datetime.fromisoformat(current['next_due']) + timedelta(seconds=1)
            scheduled = schedule_company_sources(self.store, at=due)['scheduled']
            self.assertEqual(len(scheduled), 1)
            with patch.dict(os.environ, self.env), patch.object(
                    PublicCompanyClient, '_request_once', side_effect=fail_feed):
                execute_operation(scheduled[0]['operation_id'])
            current = self.monitor()
            self.assertEqual(current['failure_count'], failures)
            self.assertEqual(current['status'], 'FAILED' if failures == 3 else 'IDLE')
            if failures < 3:
                self.assertIsNone(current['rediscovery_operation_id'])
            source_view = next(row for row in list_company_source_view(self.store)
                               if row['id'] == self.source['id'])
            self.assertEqual(source_view['monitoring']['failure_count'], failures)

        rediscovery_id = self.monitor()['rediscovery_operation_id']
        self.assertIsNotNone(rediscovery_id, 'the third retryable failure should queue rediscovery')
        with self.store.engine.begin() as connection:
            params = connection.execute(select(m.operations.c.params).where(
                m.operations.c.id == rediscovery_id)).scalar_one()
            connection.execute(update(m.operations).where(
                m.operations.c.id == rediscovery_id).values(
                    params={**params, 'profile_id': 'fixture'}))
        with self.store.engine.connect() as connection:
            rediscovery = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == rediscovery_id)).mappings().one())
            queued_discoveries = [dict(row) for row in connection.execute(select(m.operations).where(
                m.operations.c.kind == 'COMPANY_DISCOVER')).mappings()
                if row['params'].get('monitoring_source_id') == self.source['id']]
        self.assertEqual(rediscovery['kind'], 'COMPANY_DISCOVER')
        self.assertEqual(rediscovery['state'], 'QUEUED')
        self.assertEqual(rediscovery['params']['trigger_reason'], 'KNOWN_SOURCE_BROKEN')
        self.assertEqual(rediscovery['params']['monitoring_source_id'], self.source['id'])
        self.assertEqual(len(queued_discoveries), 1, 'only one rediscovery may be queued for this failure transition')
        with self.store.engine.connect() as connection:
            self.assertEqual(len(connection.execute(select(m.company_sources.c.id)).all()), 1)
            self.assertEqual(connection.execute(select(m.company_sources.c.endpoint)).scalar_one(),
                             'https://employer.example/jobs.json')

        due = datetime.fromisoformat(self.monitor()['next_due']) + timedelta(seconds=1)
        self.assertEqual(schedule_company_sources(self.store, at=due)['scheduled'], [])
        with self.assertRaisesRegex(ValueError, 'MONITOR_ACTIVE_OPERATION'):
            queue_refresh(self.store, self.source['id'], 'fixture')

        # A failed rediscovery is terminal but does not replace the preserved
        # source; the user can then choose to retry that source explicitly.
        def fail_discovery(url, deadline):
            if httpx.URL(url).path == '/robots.txt':
                return self.fetch(url, deadline)
            raise HTTPStatusError(503)
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, '_request_once', side_effect=fail_discovery):
            rediscovery_result = execute_operation(rediscovery_id)
        self.assertEqual(rediscovery_result['status'], 'BLOCKED', rediscovery_result)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.company_sources.c.endpoint)).scalar_one(),
                             'https://employer.example/jobs.json')

        with self.store.engine.begin() as connection:
            old_attempt = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
            connection.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id']
            ).values(last_attempt=old_attempt))
        queued = queue_refresh(self.store, self.source['id'], 'fixture')
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, '_request_once', self.fetch):
            result = execute_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'COMPLETED', result)
        self.assertEqual(self.monitor()['status'], 'HEALTHY')
        self.assertEqual(self.monitor()['failure_count'], 0)

    def test_repeated_parser_failures_preserve_source_configuration_and_history_after_reopen(self):
        self.configure()

        def fail_feed(url, deadline):
            if httpx.URL(url).path == '/jobs.json':
                raise HTTPStatusError(503)
            return self.fetch(url, deadline)

        for _ in range(3):
            current = self.monitor()
            due = (datetime.fromisoformat(current['next_due']) + timedelta(seconds=1)
                   if current['next_due'] else datetime.now(timezone.utc))
            scheduled = schedule_company_sources(self.store, at=due)['scheduled']
            self.assertEqual(len(scheduled), 1)
            with patch.dict(os.environ, self.env), patch.object(
                    PublicCompanyClient, '_request_once', side_effect=fail_feed):
                execute_operation(scheduled[0]['operation_id'])

        reopened = Store(self.store.url)
        retained = next(row for row in list_company_source_view(reopened)
                        if row['id'] == self.source['id'])
        self.assertEqual(retained['id'], self.source['id'])
        self.assertTrue(retained['enabled'])
        self.assertTrue(retained['discovered_automatically'])
        self.assertEqual(retained['provider'], 'json_feed')
        self.assertEqual(retained['career_url'], 'https://employer.example/careers')
        self.assertEqual(retained['collection_strategy'], 'PUBLIC_JSON')
        self.assertEqual(retained['monitoring']['status'], 'FAILED')
        self.assertEqual(retained['monitoring']['failure_count'], 3)
        failures = [event for event in retained['provenance']['events']
                    if event['action'] == 'COMPANY_SOURCE_REFRESH_FAILED']
        self.assertEqual(len(failures), 3)
        with reopened.engine.connect() as connection:
            source = connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == self.source['id'])).mappings().one()
        self.assertEqual(source['endpoint'], 'https://employer.example/jobs.json')
        self.assertEqual(source['enabled'], True)
        reopened.engine.dispose()

    def test_forbidden_feed_stays_blocked_without_automatic_retry(self):
        self.configure()
        scheduled = schedule_company_sources(self.store)['scheduled']
        self.assertEqual(len(scheduled), 1)

        def forbid_feed(url, deadline):
            if httpx.URL(url).path == '/jobs.json':
                raise HTTPStatusError(403)
            return self.fetch(url, deadline)

        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, '_request_once', side_effect=forbid_feed):
            execute_operation(scheduled[0]['operation_id'])

        monitor = self.monitor()
        self.assertEqual(monitor['status'], 'BLOCKED')
        self.assertIsNone(monitor['rediscovery_operation_id'])
        retry_at = datetime.fromisoformat(monitor['next_due']) + timedelta(seconds=1)
        self.assertEqual(schedule_company_sources(self.store, at=retry_at)['scheduled'], [])

    def test_commit_receipt_prevents_crawl_replay_after_worker_crash(self):
        self.configure()
        queued = queue_refresh(self.store, self.source['id'], 'fixture')
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', self.fetch):
            queued_result = execute_operation(queued['operation_id'])
        self.assertEqual(queued_result['status'], 'COMPLETED', self._operation_failure_reason(queued_result))
        with self.store.engine.begin() as c:
            c.execute(update(m.operations).where(m.operations.c.id == queued['operation_id']).values(state='QUEUED'))
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, 'get', side_effect=AssertionError('committed operation replay')):
            result = execute_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'COMPLETED')
        self.assertEqual(self.store.count('source_quality_observations'), 1)

    def test_monitor_view_explains_faster_interval_from_current_profile_strong_matches(self):
        from services.company_discovery.quality import record_observation

        configure_monitoring(self.store, self.source['id'], source_version(self.source), 0, 3600,
                             jitter_seconds=120)
        at = datetime.now(timezone.utc)
        observed_at = at.isoformat()
        profile = self.store.profile('fixture')
        with self.store.engine.begin() as connection:
            observation_id = record_observation(
                connection, company_source_id=self.source['id'], observed_at=at,
                source_endpoint=self.source['endpoint'], succeeded=True, available=True,
                enumerated=3, accepted=3,
            )
            for index in range(3):
                job_id = f'learning-job-{index}'
                posting_id = f'learning-posting-{index}'
                snapshot_id = f'learning-snapshot-{index}'
                upsert(connection, m.jobs, {
                    'id': job_id, 'company_id': self.company, 'requisition': f'LEARN-{index}',
                    'title': 'Network administrator', 'description': 'Python and SQL operations',
                    'skills': ['Python', 'SQL'], 'location': 'Remote', 'remote_type': 'REMOTE',
                    'attributes': {},
                })
                upsert(connection, m.postings, {
                    'id': posting_id, 'job_id': job_id, 'source': f"company-feed:{self.source['id']}",
                    'source_job_id': f'LEARN-{index}', 'source_url': self.source['endpoint'],
                    'application_url': f'https://employer.example/jobs/{index}', 'raw': {},
                    'fetched_at': observed_at,
                })
                upsert(connection, m.posting_snapshots, {
                    'id': snapshot_id, 'posting_id': posting_id, 'raw': {}, 'sha256': str(index) * 64,
                    'retrieved_at': observed_at,
                })
                upsert(connection, m.posting_value_candidates, {
                    'id': f'learning-candidate-{index}', 'posting_id': posting_id,
                    'posting_snapshot_id': snapshot_id, 'company_source_id': self.source['id'],
                    'quality_observation_id': observation_id, 'observed_at': observed_at,
                    'normalized': {'title': 'Network administrator'},
                    'application_url': f'https://employer.example/jobs/{index}',
                })
                upsert(connection, m.matches, {
                    'id': identity(job_id, 'fixture', profile['version']), 'job_id': job_id,
                    'profile_id': 'fixture', 'profile_version': profile['version'], 'score': 90,
                    'missing': [], 'components': {},
                })

            # A second posting for the same job must not increase the sample.
            upsert(connection, m.postings, {
                'id': 'secondary-post', 'job_id': job_id, 'source': 'second-feed',
                'source_job_id': 'second', 'source_url': self.source['endpoint'],
                'application_url': 'https://employer.example/jobs/second', 'raw': {},
                'fetched_at': observed_at,
            })
            upsert(connection, m.posting_snapshots, {
                'id': 'second-snapshot', 'posting_id': 'secondary-post', 'raw': {},
                'sha256': 'a' * 64, 'retrieved_at': observed_at,
            })
            upsert(connection, m.posting_value_candidates, {
                'id': 'secondary-candidate', 'posting_id': 'secondary-post',
                'posting_snapshot_id': 'second-snapshot', 'company_source_id': self.source['id'],
                'quality_observation_id': observation_id, 'observed_at': observed_at,
                'normalized': {'title': 'Network administrator'},
                'application_url': 'https://employer.example/jobs/second',
            })
            from services.company_discovery.source_learning import source_schedule_learning
            baselines = {self.source['id']: 3600}
            self.assertEqual(source_schedule_learning(connection, baselines, [], at=at), {})
            connection.execute(update(m.matches).where(m.matches.c.job_id == job_id)
                               .values(profile_version='older-version'))
            stale = source_schedule_learning(connection, baselines, ['fixture'], at=at)
            self.assertEqual(stale[self.source['id']]['strong_matches_90d'], 2)
            self.assertEqual(stale[self.source['id']]['mode'], 'BASELINE')
            connection.execute(update(m.matches).where(m.matches.c.job_id == job_id)
                               .values(profile_version=profile['version']))

        view = next(row for row in list_company_source_view(self.store, profile_id='fixture')
                    if row['id'] == self.source['id'])
        learning = view['monitoring']['schedule_learning']
        self.assertEqual(learning['mode'], 'PRODUCTIVE')
        self.assertEqual(learning['baseline_seconds'], 3600)
        self.assertEqual(learning['effective_seconds'], 1800)
        self.assertEqual(learning['sampled_jobs_90d'], 3)
        self.assertEqual(learning['strong_matches_90d'], 3)
        self.assertIn('3 strong matches', learning['reason'])
        self.assertEqual(self.monitor()['poll_interval'], 3600,
                         'learning must not overwrite the user-configured baseline')

        due = datetime.fromisoformat(self.monitor()['next_due']) + timedelta(seconds=1)
        scheduled = schedule_company_sources(self.store, at=due)['scheduled']
        self.assertEqual(len(scheduled), 1)
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', self.fetch):
            self.assertEqual(execute_operation(scheduled[0]['operation_id'])['status'], 'COMPLETED')
        completed = self.monitor()
        completed_at = datetime.fromisoformat(completed['updated_at'])
        next_due = datetime.fromisoformat(completed['next_due'])
        from services.company_discovery.monitoring_policy import next_due as policy_due
        self.assertEqual(next_due, policy_due(completed, completed_at, interval=1800))
        self.assertGreaterEqual((next_due - completed_at).total_seconds(), 1800)
        self.assertLessEqual((next_due - completed_at).total_seconds(), 1920)
        self.assertEqual(completed['poll_interval'], 3600,
                         'the user-configured interval remains the stored baseline')

    def test_monitor_view_lengthens_schedule_after_six_months_without_relevant_jobs(self):
        from services.company_discovery.quality import record_observation

        self.configure()
        at = datetime.now(timezone.utc)
        with self.store.engine.begin() as connection:
            # The previous endpoint is outside the active source's history.
            record_observation(
                connection, company_source_id=self.source['id'], observed_at=at,
                source_endpoint='https://employer.example/inactive.json',
                succeeded=True, available=True, enumerated=0, accepted=0,
            )
            for days_ago in (179, 90, 0):
                record_observation(
                    connection, company_source_id=self.source['id'],
                    observed_at=at - timedelta(days=days_ago),
                    source_endpoint=self.source['endpoint'], succeeded=True, available=True,
                    enumerated=0, accepted=0,
                )

        view = next(row for row in list_company_source_view(self.store, profile_id='fixture')
                    if row['id'] == self.source['id'])
        learning = view['monitoring']['schedule_learning']
        self.assertEqual(learning['mode'], 'UNPRODUCTIVE')
        self.assertEqual(learning['effective_seconds'], 7200)
        self.assertEqual(learning['successful_refreshes_180d'], 3)
        self.assertGreaterEqual(learning['history_span_days'], 178)
        self.assertIn('roughly six months', learning['reason'])
        self.assertEqual(self.monitor()['poll_interval'], 3600,
                         'learning must not rewrite the user-configured baseline')

        # Keep this refresh unproductive: the shared worker fixture normally
        # returns a job and can legitimately change the learning inputs.
        self.pages['/jobs.json'] = json.dumps({
            'version': 'https://jsonfeed.org/version/1.1', 'items': [],
        })
        due = datetime.fromisoformat(self.monitor()['next_due']) + timedelta(seconds=1)
        scheduled = schedule_company_sources(self.store, at=due)['scheduled']
        self.assertEqual(len(scheduled), 1)
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', self.fetch):
            self.assertEqual(execute_operation(scheduled[0]['operation_id'])['status'], 'COMPLETED')
        self.assertTrue(self.seen, 'the owned synthetic refresh should use the fixture transport')
        self.assertTrue(all(url.startswith('https://employer.example/') for url in self.seen))

        reopened = Store(self.store.url)
        try:
            completed_view = next(row for row in list_company_source_view(reopened, profile_id='fixture')
                                  if row['id'] == self.source['id'])
            completed_learning = completed_view['monitoring']['schedule_learning']
            with reopened.engine.connect() as connection:
                persisted_endpoint = connection.execute(select(m.company_sources.c.endpoint)
                    .where(m.company_sources.c.id == self.source['id'])).scalar_one()
                completed = dict(connection.execute(select(m.company_source_monitoring)
                    .where(m.company_source_monitoring.c.source_id == self.source['id'])).mappings().one())
            completed_at = datetime.fromisoformat(completed['updated_at'])
            next_refresh = datetime.fromisoformat(completed['next_due'])
            from services.company_discovery.monitoring_policy import next_due as policy_due
            self.assertEqual(next_refresh, policy_due(completed, completed_at, interval=7200))
            self.assertGreaterEqual((next_refresh - completed_at).total_seconds(), 7200)
            self.assertLessEqual((next_refresh - completed_at).total_seconds(), 7320)
            self.assertEqual(completed['poll_interval'], 3600,
                             'the user-configured interval remains the stored baseline after reopen')
            self.assertEqual(persisted_endpoint, self.source['endpoint'])
            self.assertEqual(completed_learning['effective_seconds'], 7200)
            with reopened.engine.connect() as connection:
                observations = connection.execute(select(m.source_quality_observations.c.source_endpoint)
                    .where(m.source_quality_observations.c.company_source_id == self.source['id'])).scalars().all()
            self.assertEqual(len(observations), 5)
            self.assertEqual(observations.count(self.source['endpoint']), 4)
        finally:
            reopened.engine.dispose()

    def test_learning_is_visible_only_to_the_sole_scheduled_profile(self):
        self.configure()
        other = copy.deepcopy(PROFILE)
        other['id'] = 'other'
        self.store.save_profile(other)

        def monitor_view(profile_id=None):
            view = list_company_source_view(self.store, profile_id=profile_id)
            return next(row['monitoring'] for row in view if row['id'] == self.source['id'])

        self.assertIn('schedule_learning', monitor_view('fixture'))
        self.assertNotIn('schedule_learning', monitor_view())
        self.assertNotIn('schedule_learning', monitor_view('other'))
        save_search_profile(self.store, dict(
            id='other-all', profile_id='other', name='Other sources', source_ids=[],
        ))
        for profile_id in ('fixture', 'other', None):
            with self.subTest(profile_id=profile_id):
                self.assertNotIn('schedule_learning', monitor_view(profile_id))

    def test_refresh_duration_is_recorded_on_monitor_and_survives_reopen(self):
        self.assertEqual(_monotonic_elapsed_ms(10.0, 10.0), 0)
        self.assertEqual(_monotonic_elapsed_ms(10.0, 10.425), 425)
        self.assertIsNone(_monotonic_elapsed_ms(10.0, 9.5))
        self.assertIsNone(_monotonic_elapsed_ms(10.0, float('nan')))
        self.assertIsNone(_monotonic_elapsed_ms(10.0, float('inf')))
        self.assertIsNone(_monotonic_elapsed_ms(False, 10.0))
        self.assertIsNone(_monotonic_elapsed_ms(0.0, 3_000_000.0))

        self.configure()
        self.assertIsNone(self.monitor()['last_collection_duration_ms'])
        initial_monitoring = list_company_source_view(self.store)[0]['monitoring']
        self.assertIsNone(initial_monitoring['duration_ms'])
        self.assertNotIn('last_collection_duration_ms', initial_monitoring)
        self.assertNotIn('completed_operation_id', initial_monitoring)

        queued = queue_refresh(self.store, self.source['id'], 'fixture')
        clock = {'now': 1000.0}
        real_monotonic = time.monotonic

        def timed_fetch(url, deadline):
            if httpx.URL(url).path == '/jobs.json':
                clock['now'] += 0.425
            return self.fetch(url, deadline)

        with (patch.dict(os.environ, self.env),
              patch('services.company_discovery.monitoring._monotonic_clock', side_effect=lambda: clock['now']),
              patch.object(PublicCompanyClient, '_request_once', side_effect=timed_fetch)):
            self.assertIs(time.monotonic, real_monotonic)
            result = execute_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'COMPLETED', self._operation_failure_reason(result))
        monitor_row = self.monitor()
        self.assertEqual(monitor_row['completed_operation_id'], queued['operation_id'])
        self.assertEqual(monitor_row['last_collection_duration_ms'], 425)
        with self.store.engine.connect() as c:
            receipts = list(c.execute(select(m.audit).where(
                m.audit.c.entity_id == self.source['id'],
                m.audit.c.action == 'COMPANY_SOURCE_REFRESHED',
            )).mappings())
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]['payload']['operation_id'], queued['operation_id'])
        self.assertEqual(receipts[0]['payload']['company_source_id'], self.source['id'])
        self.assertEqual(receipts[0]['payload']['duration_ms'], 425)
        self.assertEqual(list_company_source_view(self.store)[0]['monitoring']['duration_ms'], 425)

        reopened = Store(self.store.url)
        try:
            self.assertEqual(list_company_source_view(reopened)[0]['monitoring']['duration_ms'], 425)
            # Replay of an already-committed operation must not rewrite its monitor duration or receipt.
            with reopened.engine.begin() as c:
                c.execute(update(m.operations).where(
                    m.operations.c.id == queued['operation_id']).values(state='QUEUED'))
            with (patch.dict(os.environ, self.env),
                  patch('services.company_discovery.monitoring._monotonic_clock', return_value=float('nan')),
                  patch.object(PublicCompanyClient, 'get', side_effect=AssertionError('committed replay'))):
                replay = execute_operation(queued['operation_id'])
            self.assertEqual(replay['status'], 'COMPLETED', self._operation_failure_reason(replay))
            self.assertEqual(list_company_source_view(reopened)[0]['monitoring']['duration_ms'], 425)
        finally:
            reopened.engine.dispose()

        # Explicit zero elapsed milliseconds and non-finite clock typed null.
        with self.store.engine.begin() as c:
            old_attempt = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
            c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id']
            ).values(last_attempt=old_attempt))
        zero_queued = queue_refresh(self.store, self.source['id'], 'fixture')
        with (patch.dict(os.environ, self.env),
              patch('services.company_discovery.monitoring._monotonic_clock', return_value=500.0),
              patch.object(PublicCompanyClient, '_request_once', self.fetch)):
            zero_result = execute_operation(zero_queued['operation_id'])
        self.assertEqual(zero_result['status'], 'COMPLETED', self._operation_failure_reason(zero_result))
        zero_duration = list_company_source_view(self.store)[0]['monitoring']['duration_ms']
        self.assertIs(type(zero_duration), int)
        self.assertEqual(zero_duration, 0)
        self.assertEqual(self.monitor()['last_collection_duration_ms'], 0)

        with self.store.engine.begin() as c:
            old_attempt = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
            c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id']
            ).values(last_attempt=old_attempt))
        nan_queued = queue_refresh(self.store, self.source['id'], 'fixture')
        nan_clock = {'now': 600.0}

        def nan_fetch(url, deadline):
            if httpx.URL(url).path == '/jobs.json':
                nan_clock['now'] = float('nan')
            return self.fetch(url, deadline)

        with (patch.dict(os.environ, self.env),
              patch('services.company_discovery.monitoring._monotonic_clock', side_effect=lambda: nan_clock['now']),
              patch.object(PublicCompanyClient, '_request_once', side_effect=nan_fetch)):
            nan_result = execute_operation(nan_queued['operation_id'])
        self.assertEqual(nan_result['status'], 'COMPLETED', self._operation_failure_reason(nan_result))
        self.assertIsNone(self.monitor()['last_collection_duration_ms'])
        self.assertIsNone(list_company_source_view(self.store)[0]['monitoring']['duration_ms'])

    def test_failed_and_cancelled_refreshes_preserve_prior_monitor_duration(self):
        self.configure()
        queued = queue_refresh(self.store, self.source['id'], 'fixture')
        clock = {'now': 200.0}

        def timed_fetch(url, deadline):
            if httpx.URL(url).path == '/jobs.json':
                clock['now'] += 0.25
            return self.fetch(url, deadline)

        with (patch.dict(os.environ, self.env),
              patch('services.company_discovery.monitoring._monotonic_clock', side_effect=lambda: clock['now']),
              patch.object(PublicCompanyClient, '_request_once', side_effect=timed_fetch)):
            result = execute_operation(queued['operation_id'])
        self.assertEqual(result['status'], 'COMPLETED', self._operation_failure_reason(result))
        self.assertEqual(self.monitor()['last_collection_duration_ms'], 250)
        self.assertEqual(list_company_source_view(self.store)[0]['monitoring']['duration_ms'], 250)

        with self.store.engine.begin() as c:
            old_attempt = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
            c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id']
            ).values(last_attempt=old_attempt))
        failed_queued = queue_refresh(self.store, self.source['id'], 'fixture')

        def fail_feed(url, deadline):
            if httpx.URL(url).path == '/jobs.json':
                raise HTTPStatusError(503)
            return self.fetch(url, deadline)

        with (patch.dict(os.environ, self.env),
              patch('services.company_discovery.monitoring._monotonic_clock', return_value=999.0),
              patch.object(PublicCompanyClient, '_request_once', side_effect=fail_feed)):
            execute_operation(failed_queued['operation_id'])
        self.assertEqual(self.monitor()['failure_count'], 1)
        self.assertEqual(self.monitor()['completed_operation_id'], queued['operation_id'])
        self.assertEqual(self.monitor()['last_collection_duration_ms'], 250)
        self.assertEqual(list_company_source_view(self.store)[0]['monitoring']['duration_ms'], 250)

        with self.store.engine.begin() as c:
            old_attempt = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
            c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id']
            ).values(last_attempt=old_attempt))
        cancel_queued = queue_refresh(self.store, self.source['id'], 'fixture')

        def cancel_feed(url, deadline):
            if httpx.URL(url).path == '/jobs.json':
                raise OperationCancelled('OPERATION_CANCELLED')
            return self.fetch(url, deadline)

        with (patch.dict(os.environ, self.env),
              patch('services.company_discovery.monitoring._monotonic_clock', return_value=999.0),
              patch.object(PublicCompanyClient, '_request_once', side_effect=cancel_feed)):
            execute_operation(cancel_queued['operation_id'])
        self.assertEqual(self.monitor()['completed_operation_id'], queued['operation_id'])
        self.assertEqual(self.monitor()['last_collection_duration_ms'], 250)
        self.assertEqual(list_company_source_view(self.store)[0]['monitoring']['duration_ms'], 250)

    def test_legacy_null_and_invalid_monitor_duration_project_unknown(self):
        self.configure()
        stamp = now()
        with self.store.engine.begin() as c:
            c.execute(m.operations.insert().values(
                id='legacy-op', kind='COMPANY_SOURCE_REFRESH', entity_id=self.source['id'],
                params={}, state='COMPLETED', updated_at=stamp,
            ))
            c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id']
            ).values(completed_operation_id='legacy-op', status='HEALTHY', updated_at=stamp))

        # Legacy monitor with completed_operation_id and null duration projects None.
        self.assertIsNone(list_company_source_view(self.store)[0]['monitoring']['duration_ms'])

        # Check constraints reject negative durations and orphan durations without completed_operation_id.
        with self.assertRaises(IntegrityError):
            with self.store.engine.begin() as c:
                c.execute(update(m.company_source_monitoring).where(
                    m.company_source_monitoring.c.source_id == self.source['id']
                ).values(last_collection_duration_ms=-1))
        with self.assertRaises(IntegrityError):
            with self.store.engine.begin() as c:
                c.execute(update(m.company_source_monitoring).where(
                    m.company_source_monitoring.c.source_id == self.source['id']
                ).values(completed_operation_id=None, last_collection_duration_ms=10))

        # Unrelated/foreign audit events never fabricate monitor duration.
        with self.store.engine.begin() as c:
            c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id']
            ).values(completed_operation_id=None, last_collection_duration_ms=None))
            self.store._audit(c, self.source['id'], 'COMPANY_SOURCE_REFRESHED', {
                'company_source_id': self.source['id'], 'operation_id': 'legacy-op',
                'jobs_enumerated': 1, 'duration_ms': 999,
            })
        self.assertIsNone(list_company_source_view(self.store)[0]['monitoring']['duration_ms'])

    def test_monitor_duration_is_isolated_per_source_and_never_read_from_audit_receipts(self):
        # Ported from c2e64b1a/f355b0f8. The view reads only this source's monitor
        # column behind a completed_operation_id, so receipt payloads are not a source.
        self.configure()
        other_source = upsert_company_job_source(
            self.store, company_id=self.company, provider='rss',
            tenant_identifier=self.company, career_url='https://employer.example/careers-rss',
            feed_url='https://employer.example/jobs.xml', collection_strategy='RSS',
            enabled=True, discovered_automatically=True, confidence=.45,
        )
        configure_monitoring(self.store, other_source['id'], source_version(other_source), 0, 3600)
        stamp = now()
        with self.store.engine.begin() as c:
            for op_id, entity in (('legacy-op', self.source['id']), ('other-op', other_source['id'])):
                c.execute(m.operations.insert().values(
                    id=op_id, kind='COMPANY_SOURCE_REFRESH', entity_id=entity,
                    params={}, state='COMPLETED', updated_at=stamp,
                ))
            c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == other_source['id']
            ).values(completed_operation_id='other-op', status='HEALTHY', updated_at=stamp,
                     last_collection_duration_ms=777))
            c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id']
            ).values(completed_operation_id='legacy-op', status='HEALTHY', updated_at=stamp,
                     last_collection_duration_ms=None))

        def view_for(source_id):
            return next(row for row in list_company_source_view(self.store) if row['id'] == source_id)

        self.assertIsNone(view_for(self.source['id'])['monitoring']['duration_ms'])
        self.assertEqual(view_for(other_source['id'])['monitoring']['duration_ms'], 777)

        # A foreign completed operation id must never borrow the other source's duration.
        with self.store.engine.begin() as c:
            c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id']
            ).values(completed_operation_id='other-op'))
        self.assertIsNone(view_for(self.source['id'])['monitoring']['duration_ms'])
        self.assertEqual(view_for(other_source['id'])['monitoring']['duration_ms'], 777)

        # An audit receipt carrying a duration never becomes the monitor duration.
        with self.store.engine.begin() as c:
            self.store._audit(c, self.source['id'], 'COMPANY_SOURCE_REFRESHED', {
                'company_source_id': self.source['id'], 'operation_id': 'other-op',
                'jobs_enumerated': 1, 'duration_ms': 999,
            })
        self.assertIsNone(view_for(self.source['id'])['monitoring']['duration_ms'])

    def _clear_cooldown(self, source_id=None):
        target_id = source_id or self.source['id']
        with self.store.engine.begin() as c:
            old_attempt = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
            c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == target_id
            ).values(last_attempt=old_attempt))

    def test_refresh_counts_one_then_one_two_two_survive_reopen_and_empty_is_zero(self):
        self.configure()
        self.assertIsNone(self.monitor()['last_collection_new_postings'])
        self.assertIsNone(self.monitor()['last_collection_duplicates'])
        initial_monitoring = list_company_source_view(self.store)[0]['monitoring']
        self.assertIsNone(initial_monitoring['new_postings'])
        self.assertIsNone(initial_monitoring['duplicates'])
        self.assertNotIn('last_collection_new_postings', initial_monitoring)
        self.assertNotIn('last_collection_duplicates', initial_monitoring)

        one = {'id': 'one', 'title': 'Python Engineer', 'content_text': 'Python SQL',
               'url': 'https://employer.example/jobs/one'}
        two = {'id': 'two', 'title': 'Data Engineer', 'content_text': 'SQL ETL',
               'url': 'https://employer.example/jobs/two'}
        self.pages['/jobs/two'] = '<html>No structured identity</html>'

        first = queue_refresh(self.store, self.source['id'], 'fixture')
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', self.fetch):
            first_result = execute_operation(first['operation_id'])
        self.assertEqual(first_result['status'], 'COMPLETED', self._operation_failure_reason(first_result))
        self.assertEqual(self.monitor()['last_collection_new_postings'], 1)
        self.assertEqual(self.monitor()['last_collection_duplicates'], 0)
        first_view = list_company_source_view(self.store)[0]['monitoring']
        self.assertEqual((first_view['new_postings'], first_view['duplicates']), (1, 0))

        self.pages['/jobs.json'] = json.dumps({
            'version': 'https://jsonfeed.org/version/1.1',
            'items': [copy.deepcopy(one), copy.deepcopy(two), copy.deepcopy(two)],
        })
        self._clear_cooldown()
        second = queue_refresh(self.store, self.source['id'], 'fixture')
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', self.fetch):
            second_result = execute_operation(second['operation_id'])
        self.assertEqual(second_result['status'], 'COMPLETED', self._operation_failure_reason(second_result))
        monitor_row = self.monitor()
        self.assertEqual(monitor_row['completed_operation_id'], second['operation_id'])
        self.assertEqual(monitor_row['last_collection_new_postings'], 1)
        self.assertEqual(monitor_row['last_collection_duplicates'], 1)
        self.assertEqual(self.store.count('canonical_jobs'), 2)
        self.assertEqual(self.store.count('job_postings'), 2)
        second_view = list_company_source_view(self.store)[0]['monitoring']
        self.assertIs(type(second_view['new_postings']), int)
        self.assertIs(type(second_view['duplicates']), int)
        self.assertEqual((second_view['new_postings'], second_view['duplicates']), (1, 1))
        with self.store.engine.connect() as c:
            receipts = list(c.execute(select(m.audit).where(
                m.audit.c.entity_id == self.source['id'],
                m.audit.c.action == 'COMPANY_SOURCE_REFRESHED',
            ).order_by(m.audit.c.timestamp.asc(), m.audit.c.id.asc())).mappings())
        latest_receipt = next(r['payload'] for r in receipts if r['payload'].get('operation_id') == second['operation_id'])
        self.assertEqual((latest_receipt['new_postings'], latest_receipt['duplicates']), (1, 1))
        self.assertEqual(latest_receipt['jobs_enumerated'], 3)

        reopened = Store(self.store.url)
        try:
            reopened_view = list_company_source_view(reopened)[0]['monitoring']
            self.assertEqual((reopened_view['new_postings'], reopened_view['duplicates']), (1, 1))
            with reopened.engine.begin() as c:
                c.execute(update(m.operations).where(
                    m.operations.c.id == second['operation_id']).values(state='QUEUED'))
            with (patch.dict(os.environ, self.env),
                  patch.object(PublicCompanyClient, 'get', side_effect=AssertionError('committed replay'))):
                replay_result = execute_operation(second['operation_id'])
            self.assertEqual(replay_result['status'], 'COMPLETED', self._operation_failure_reason(replay_result))
            replayed_view = list_company_source_view(reopened)[0]['monitoring']
            self.assertEqual((replayed_view['new_postings'], replayed_view['duplicates']), (1, 1))
        finally:
            reopened.engine.dispose()

        self.pages['/jobs.json'] = json.dumps({'version': 'https://jsonfeed.org/version/1.1', 'items': []})
        self._clear_cooldown()
        third = queue_refresh(self.store, self.source['id'], 'fixture')
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', self.fetch):
            third_result = execute_operation(third['operation_id'])
        self.assertEqual(third_result['status'], 'COMPLETED', self._operation_failure_reason(third_result))
        self.assertEqual(self.monitor()['last_collection_new_postings'], 0)
        self.assertEqual(self.monitor()['last_collection_duplicates'], 0)
        empty_view = list_company_source_view(self.store)[0]['monitoring']
        self.assertIs(type(empty_view['new_postings']), int)
        self.assertIs(type(empty_view['duplicates']), int)
        self.assertEqual((empty_view['new_postings'], empty_view['duplicates']), (0, 0))

    def test_changed_raw_failed_and_cancelled_refreshes_preserve_prior_counts(self):
        self.configure()
        one = {'id': 'one', 'title': 'Python Engineer', 'content_text': 'Python SQL',
               'url': 'https://employer.example/jobs/one'}
        two = {'id': 'two', 'title': 'Data Engineer', 'content_text': 'SQL ETL',
               'url': 'https://employer.example/jobs/two'}
        self.pages['/jobs/two'] = '<html>No structured identity</html>'
        self.pages['/jobs.json'] = json.dumps({
            'version': 'https://jsonfeed.org/version/1.1',
            'items': [one, two, copy.deepcopy(two)],
        })
        seeded = queue_refresh(self.store, self.source['id'], 'fixture')
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', self.fetch):
            seeded_result = execute_operation(seeded['operation_id'])
        self.assertEqual(seeded_result['status'], 'COMPLETED', self._operation_failure_reason(seeded_result))
        self.assertEqual((self.monitor()['last_collection_new_postings'],
                          self.monitor()['last_collection_duplicates']), (2, 1))

        self._clear_cooldown()
        failed_queued = queue_refresh(self.store, self.source['id'], 'fixture')

        def fail_feed(url, deadline):
            if httpx.URL(url).path == '/jobs.json':
                raise HTTPStatusError(503)
            return self.fetch(url, deadline)

        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', side_effect=fail_feed):
            execute_operation(failed_queued['operation_id'])
        self.assertEqual(self.monitor()['completed_operation_id'], seeded['operation_id'])
        self.assertEqual((self.monitor()['last_collection_new_postings'],
                          self.monitor()['last_collection_duplicates']), (2, 1))

        self._clear_cooldown()
        cancel_queued = queue_refresh(self.store, self.source['id'], 'fixture')

        def cancel_feed(url, deadline):
            if httpx.URL(url).path == '/jobs.json':
                raise OperationCancelled('OPERATION_CANCELLED')
            return self.fetch(url, deadline)

        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', side_effect=cancel_feed):
            execute_operation(cancel_queued['operation_id'])
        self.assertEqual(self.monitor()['completed_operation_id'], seeded['operation_id'])
        self.assertEqual((self.monitor()['last_collection_new_postings'],
                          self.monitor()['last_collection_duplicates']), (2, 1))

        self.pages['/jobs.json'] = json.dumps({
            'version': 'https://jsonfeed.org/version/1.1',
            'items': [two, {**two, 'title': 'Data Engineer Changed'}],
        })
        self._clear_cooldown()
        changed_raw = queue_refresh(self.store, self.source['id'], 'fixture')
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', self.fetch):
            changed_result = execute_operation(changed_raw['operation_id'])
        self.assertEqual(changed_result['status'], 'BLOCKED', self._operation_failure_reason(changed_result))
        self.assertEqual(self.monitor()['completed_operation_id'], seeded['operation_id'])
        self.assertEqual((self.monitor()['last_collection_new_postings'],
                          self.monitor()['last_collection_duplicates']), (2, 1))
        view = list_company_source_view(self.store)[0]['monitoring']
        self.assertEqual((view['new_postings'], view['duplicates']), (2, 1))

    def test_canonical_alias_counts_first_source_persistence_and_public_html_withholds_duplicates(self):
        rss_source = upsert_company_job_source(
            self.store, company_id=self.company, provider='rss', tenant_identifier=self.company,
            career_url='https://employer.example/careers-rss', feed_url='https://employer.example/jobs.xml',
            collection_strategy='RSS', enabled=True, discovered_automatically=True, confidence=0.45,
        )
        import_company_feed_jobs(
            self.store, company_id=self.company, source_id=rss_source['id'],
            provider='rss', tenant=self.company, endpoint=rss_source['endpoint'],
            strategy='RSS', items=[{
                'guid': 'rss-one', 'title': 'Python Engineer',
                'link': 'https://employer.example/jobs/one', 'description': 'Python SQL',
            }],
        )
        self.assertEqual(self.store.count('canonical_jobs'), 1)
        self.assertEqual(self.store.count('job_postings'), 1)

        self.configure()
        queued = queue_refresh(self.store, self.source['id'], 'fixture')
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', self.fetch):
            queued_result = execute_operation(queued['operation_id'])
        self.assertEqual(queued_result['status'], 'COMPLETED', self._operation_failure_reason(queued_result))
        self.assertEqual(self.store.count('canonical_jobs'), 1)
        self.assertEqual(self.store.count('job_postings'), 2)
        view = next(row['monitoring'] for row in list_company_source_view(self.store) if row['id'] == self.source['id'])
        self.assertEqual((view['new_postings'], view['duplicates']), (1, 0))

        html_company = identity('public-company-origin', 'https://html.example')
        with self.store.engine.begin() as c:
            upsert(c, m.companies, dict(id=html_company, name='HTML Employer', domain=''))
        html_source = upsert_company_job_source(
            self.store, company_id=html_company, provider='structured_html', tenant_identifier=html_company,
            career_url='https://html.example/careers', collection_strategy='PUBLIC_HTML',
            enabled=True, discovered_automatically=True, confidence=0.45,
        )
        configure_monitoring(self.store, html_source['id'], source_version(html_source), 0, 3600)
        posting = json.dumps({
            '@context': 'https://schema.org', '@type': 'JobPosting',
            'identifier': {'@type': 'PropertyValue', 'value': 'html-one'},
            'title': 'Python Engineer', 'url': 'https://html.example/jobs/html-one',
            'hiringOrganization': {'@type': 'Organization', 'name': 'HTML Employer'},
            'potentialAction': {'@type': 'ApplyAction', 'target': 'https://html.example/jobs/html-one'},
        })
        html_pages = {
            '/robots.txt': 'User-agent: *\nAllow: /',
            '/careers': (
                f'<html><script type="application/ld+json">{posting}</script>'
                f'<script type="application/ld+json">{posting}</script></html>'
            ),
        }

        def html_fetch(url, deadline):
            request = httpx.Request('GET', url)
            return httpx.Response(
                200, text=html_pages[request.url.path],
                headers={'content-type': 'text/html; charset=utf-8'}, request=request,
            )

        html_queued = queue_refresh(self.store, html_source['id'], 'fixture')
        with patch.dict(os.environ, self.env), patch.object(PublicCompanyClient, '_request_once', side_effect=html_fetch):
            html_result = execute_operation(html_queued['operation_id'])
        self.assertEqual(html_result['status'], 'COMPLETED', self._operation_failure_reason(html_result))
        html_view = next(row['monitoring'] for row in list_company_source_view(self.store) if row['id'] == html_source['id'])
        self.assertEqual(html_view['new_postings'], 1)
        self.assertIsNone(html_view['duplicates'])

    def test_legacy_null_and_invalid_monitor_counts_project_unknown(self):
        self.configure()
        stamp = now()
        with self.store.engine.begin() as c:
            c.execute(m.operations.insert().values(
                id='legacy-op', kind='COMPANY_SOURCE_REFRESH', entity_id=self.source['id'],
                params={}, state='COMPLETED', updated_at=stamp,
            ))
            c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id']
            ).values(completed_operation_id='legacy-op', status='HEALTHY', updated_at=stamp))

        legacy_view = list_company_source_view(self.store)[0]['monitoring']
        self.assertIsNone(legacy_view['new_postings'])
        self.assertIsNone(legacy_view['duplicates'])

        for values in (
            dict(last_collection_new_postings=-1),
            dict(last_collection_duplicates=-1),
            dict(completed_operation_id=None, last_collection_new_postings=1),
            dict(completed_operation_id=None, last_collection_duplicates=0),
        ):
            with self.assertRaises(IntegrityError):
                with self.store.engine.begin() as c:
                    c.execute(update(m.company_source_monitoring).where(
                        m.company_source_monitoring.c.source_id == self.source['id']
                    ).values(**values))

        with self.store.engine.begin() as c:
            c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id']
            ).values(completed_operation_id=None, last_collection_new_postings=None, last_collection_duplicates=None))
            self.store._audit(c, self.source['id'], 'COMPANY_SOURCE_REFRESHED', {
                'company_source_id': self.source['id'], 'operation_id': 'legacy-op',
                'jobs_enumerated': 2, 'new_postings': 9, 'duplicates': 4,
            })
        uncompleted_view = list_company_source_view(self.store)[0]['monitoring']
        self.assertIsNone(uncompleted_view['new_postings'])
        self.assertIsNone(uncompleted_view['duplicates'])
