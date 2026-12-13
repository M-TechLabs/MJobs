import copy
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.sources import list_company_source_view, upsert_company_job_source
from services.company_discovery.domains import record_company_domain
from services.company_discovery.public_client import HTTPStatusError, PublicCompanyClient, PublicFetchError
from services.company_discovery.monitoring import configure_monitoring, source_version, schedule_company_sources, queue_refresh
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE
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
            self.assertEqual(execute_operation(queued['operation_id'])['status'], 'COMPLETED')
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
