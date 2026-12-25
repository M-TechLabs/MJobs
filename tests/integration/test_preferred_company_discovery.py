"""Explicit preference drives existing durable discovery, without guessed origins."""
from copy import deepcopy
from pathlib import Path
import tempfile
import os
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.company_preferences import create_company_preferences_router
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.company_discovery.requests import list_discovery_requests
from services.company_discovery.domains import record_company_domain
from services.company_discovery.public_client import PublicCompanyClient
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.greenhouse import Greenhouse
from tests.integration.test_greenhouse import RAW
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


class PreferredCompanyDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(f"sqlite:///{(Path(self.temp.name) / 'preferred.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode('PERSONAL')
        profile = deepcopy(PROFILE)
        profile['facts'] = []
        profile.setdefault('preferences', {})['company_discovery'] = {
            'minimum_match_for_discovery': 100, 'priority_match_for_discovery': 100}
        self.store.save_profile(profile)
        self.company_id = identity('greenhouse', 'example')
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=self.company_id, name='Existing Employer', domain=''))
        source_id = configure_source(self.store, 'example')
        def board(request):
            return httpx.Response(200, json={'jobs': [RAW], 'meta': {'total': 1}}
                if request.url.path.endswith('/jobs') else {'name': 'Existing Employer'})
        collect_source(self.store, source_id, 'fixture', transport=httpx.MockTransport(board))
        self.assertEqual(list_discovery_requests(self.store), [])
        with self.store.engine.connect() as connection:
            self.job_id = connection.execute(select(m.jobs.c.id)).scalar_one()
        app = FastAPI()
        app.include_router(create_company_preferences_router(self.store))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.url = f'/profiles/fixture/company-preferences/{self.company_id}'

    def prefer(self, request_id='prefer-1', **overrides):
        return self.client.put(self.url, json={
            'status': 'PREFERRED', 'request_id': request_id, 'job_id': self.job_id, **overrides})

    def _add_source_backed_job(self, job_id, score):
        with self.store.engine.begin() as connection:
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == self.job_id)).mappings().one())
            posting = dict(connection.execute(select(m.postings).where(
                m.postings.c.job_id == self.job_id)).mappings().first())
            snapshot = dict(connection.execute(select(m.posting_snapshots).where(
                m.posting_snapshots.c.posting_id == posting['id'])).mappings().first())
            candidate = dict(connection.execute(select(m.posting_value_candidates).where(
                m.posting_value_candidates.c.posting_id == posting['id'])).mappings().first())
            candidate_id = f'cand-{job_id}'
            posting_id = f'post-{job_id}'
            snapshot_id = f'snap-{job_id}'
            job.update(
                id=job_id,
                requisition=f'req-{job_id}',
                attributes={
                    **job['attributes'],
                    'source_resolution': {
                        'selected_candidate_id': candidate_id,
                        'authority': 'AGGREGATOR',
                    },
                },
            )
            connection.execute(m.jobs.insert().values(**job))
            connection.execute(m.postings.insert().values(**{
                **posting, 'id': posting_id, 'job_id': job_id,
                'source_job_id': f'source-{job_id}',
            }))
            connection.execute(m.posting_snapshots.insert().values(**{
                **snapshot, 'id': snapshot_id, 'posting_id': posting_id,
                'sha256': '1' * 64,
            }))
            connection.execute(m.posting_value_candidates.insert().values(**{
                **candidate, 'id': candidate_id, 'posting_id': posting_id,
                'posting_snapshot_id': snapshot_id,
            }))
            profile = self.store.profile('fixture')
            connection.execute(m.matches.insert().values(
                id=f'match-{job_id}', job_id=job_id, profile_id=profile['id'],
                profile_version=profile['version'], score=score,
                missing=[], components={},
            ))

    def test_known_low_match_preference_creates_durable_review_once(self):
        response = self.prefer()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['discovery']['status'], 'NEEDS_ORIGIN_REVIEW')
        requests = list_discovery_requests(self.store)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]['reasons'], ['USER_PREFERRED_COMPANY'])
        self.assertIsNone(requests[0]['operation_id'])
        self.assertTrue(self.prefer().json()['replayed'])
        self.assertEqual(len(list_discovery_requests(self.store)), 1)
        reopened = Store(self.store.url)
        try:
            self.assertEqual(list_discovery_requests(reopened)[0]['id'], requests[0]['id'])
        finally:
            reopened.engine.dispose()

    def test_preference_without_job_context_selects_source_backed_context(self):
        url = f'/profiles/fixture/company-preferences/{self.company_id}'
        first = self.client.put(url, json={
            'status': 'PREFERRED', 'request_id': 'prefer-without-job'})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()['status'], 'PREFERRED')
        self.assertEqual(first.json()['discovery']['status'], 'NEEDS_ORIGIN_REVIEW')
        self.assertFalse(first.json()['replayed'])
        requests = list_discovery_requests(self.store)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]['reasons'], ['USER_PREFERRED_COMPANY'])
        self.assertIsNone(requests[0]['operation_id'])
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(
                select(m.company_discovery_requests.c.trigger_job_id)
            ).scalar_one(), self.job_id)
        replay = self.client.put(url, json={
            'status': 'PREFERRED', 'request_id': 'prefer-without-job'})
        self.assertTrue(replay.json()['replayed'])
        self.assertEqual(replay.json()['discovery'], first.json()['discovery'])
        self.assertEqual(len(list_discovery_requests(self.store)), 1)

    def test_preference_without_job_context_prefers_highest_current_match(self):
        self._add_source_backed_job('job-high', 99.0)
        response = self.client.put(
            f'/profiles/fixture/company-preferences/{self.company_id}',
            json={'status': 'PREFERRED', 'request_id': 'prefer-high-match'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(
                select(m.company_discovery_requests.c.trigger_job_id)
            ).scalar_one(), 'job-high')

    def test_preference_without_job_context_breaks_equal_score_ties_by_job_id(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == self.job_id,
            ).values(score=50.0))
        self._add_source_backed_job('tie-job', 50.0)
        expected = min(self.job_id, 'tie-job')
        response = self.client.put(
            f'/profiles/fixture/company-preferences/{self.company_id}',
            json={'status': 'PREFERRED', 'request_id': 'prefer-tie'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(
                select(m.company_discovery_requests.c.trigger_job_id)
            ).scalar_one(), expected)

    def test_preference_without_job_context_skips_fictional_and_mismatched_candidates(self):
        with self.store.engine.begin() as connection:
            template = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == self.job_id)).mappings().one())
            selected = template['attributes']['source_resolution']['selected_candidate_id']
            profile = self.store.profile('fixture')
            for job_id, attributes in (
                ('fictional-job', {**template['attributes'], 'fictional': True}),
                ('mismatch-job', {
                    **template['attributes'],
                    'fictional': False,
                    'source_resolution': {
                        'selected_candidate_id': selected,
                        'authority': 'AGGREGATOR',
                    },
                }),
            ):
                connection.execute(m.jobs.insert().values(**{
                    **template,
                    'id': job_id,
                    'requisition': f'req-{job_id}',
                    'attributes': attributes,
                }))
                connection.execute(m.matches.insert().values(
                    id=f'match-{job_id}', job_id=job_id,
                    profile_id=profile['id'],
                    profile_version=profile['version'], score=100.0,
                    missing=[], components={},
                ))
        response = self.client.put(
            f'/profiles/fixture/company-preferences/{self.company_id}',
            json={'status': 'PREFERRED', 'request_id': 'prefer-skip-invalid'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(
                select(m.company_discovery_requests.c.trigger_job_id)
            ).scalar_one(), self.job_id)

    def test_preference_without_job_context_pages_past_ineligible_source_backed_rows(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == self.job_id,
            ).values(score=1.0))
            template = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == self.job_id)).mappings().one())
            posting = dict(connection.execute(select(m.postings).where(
                m.postings.c.job_id == self.job_id)).mappings().first())
            snapshot = dict(connection.execute(select(m.posting_snapshots).where(
                m.posting_snapshots.c.posting_id == posting['id'])).mappings().first())
            candidate = dict(connection.execute(select(m.posting_value_candidates).where(
                m.posting_value_candidates.c.posting_id == posting['id'])).mappings().first())
            self_selected = template['attributes']['source_resolution']['selected_candidate_id']
            profile = self.store.profile('fixture')
            jobs, postings, snapshots, candidates, matches = [], [], [], [], []
            for index in range(130):
                job_id = f'paged-ineligible-{index:03d}'
                posting_id = f'paged-post-{index:03d}'
                snapshot_id = f'paged-snap-{index:03d}'
                candidate_id = f'paged-cand-{index:03d}'
                jobs.append({
                    **template,
                    'id': job_id,
                    'requisition': f'paged-req-{index:03d}',
                    'attributes': {
                        **template['attributes'],
                        'fictional': False,
                        'source_resolution': {
                            'selected_candidate_id': self_selected,
                            'authority': 'AGGREGATOR',
                        },
                    },
                })
                postings.append({
                    **posting, 'id': posting_id, 'job_id': job_id,
                    'source_job_id': f'paged-source-{index:03d}',
                })
                snapshots.append({
                    **snapshot, 'id': snapshot_id, 'posting_id': posting_id,
                })
                candidates.append({
                    **candidate, 'id': candidate_id, 'posting_id': posting_id,
                    'posting_snapshot_id': snapshot_id,
                })
                matches.append({
                    'id': f'paged-match-{index:03d}', 'job_id': job_id,
                    'profile_id': profile['id'],
                    'profile_version': profile['version'], 'score': 100.0,
                    'missing': [], 'components': {},
                })
            connection.execute(m.jobs.insert(), jobs)
            connection.execute(m.postings.insert(), postings)
            connection.execute(m.posting_snapshots.insert(), snapshots)
            connection.execute(m.posting_value_candidates.insert(), candidates)
            connection.execute(m.matches.insert(), matches)
        response = self.client.put(
            f'/profiles/fixture/company-preferences/{self.company_id}',
            json={'status': 'PREFERRED', 'request_id': 'prefer-paged-winner'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(
                select(m.company_discovery_requests.c.trigger_job_id)
            ).scalar_one(), self.job_id)

    def test_preference_without_job_context_jobs_without_sources_are_nonqueued(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id='jobs-no-source', name='Jobs Without Source', domain=''))
            template = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == self.job_id)).mappings().one())
            connection.execute(m.jobs.insert().values(**{
                **template,
                'id': 'no-source-only-job',
                'company_id': 'jobs-no-source',
                'requisition': 'no-source-only-req',
                'attributes': {},
            }))
            profile = self.store.profile('fixture')
            connection.execute(m.matches.insert().values(
                id='no-source-only-match',
                job_id='no-source-only-job',
                profile_id=profile['id'],
                profile_version=profile['version'],
                score=99.0,
                missing=[],
                components={},
            ))
        response = self.client.put(
            '/profiles/fixture/company-preferences/jobs-no-source',
            json={'status': 'PREFERRED', 'request_id': 'prefer-jobs-no-source'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['discovery'], {
            'request_id': None,
            'status': 'NOT_QUEUED',
            'reason': 'POLICY_OR_SOURCE_NOT_ELIGIBLE',
        })
        self.assertEqual(list_discovery_requests(self.store), [])

    def test_preference_without_job_context_source_less_company_is_nonqueued(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id='source-less-company', name='Source-less Employer', domain=''))
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == self.job_id)).mappings().one())
            job.update(
                id='source-less-job',
                company_id='source-less-company',
                requisition='source-less-req',
            )
            connection.execute(m.jobs.insert().values(**job))
            profile = self.store.profile('fixture')
            connection.execute(m.matches.insert().values(
                id='source-less-match',
                job_id='source-less-job',
                profile_id=profile['id'],
                profile_version=profile['version'],
                score=99.0,
                missing=[],
                components={},
            ))
        response = self.client.put(
            '/profiles/fixture/company-preferences/source-less-company',
            json={'status': 'PREFERRED', 'request_id': 'prefer-source-less'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'PREFERRED')
        self.assertEqual(response.json()['discovery'], {
            'request_id': None,
            'status': 'NOT_QUEUED',
            'reason': 'POLICY_OR_SOURCE_NOT_ELIGIBLE',
        })
        self.assertEqual(list_discovery_requests(self.store), [])

    def test_preference_with_manual_source_less_job_context_is_explicitly_nonqueued(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id='manual-company', name='Manual Employer', domain=''))
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == self.job_id)).mappings().one())
            job.update(
                id='manual-job',
                company_id='manual-company',
                requisition='manual-req',
                attributes={},
            )
            connection.execute(m.jobs.insert().values(**job))
        response = self.client.put(
            '/profiles/fixture/company-preferences/manual-company',
            json={'status': 'PREFERRED', 'request_id': 'prefer-manual',
                  'job_id': 'manual-job'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'PREFERRED')
        self.assertEqual(response.json()['discovery'], {
            'request_id': None,
            'status': 'NOT_QUEUED',
            'reason': 'POLICY_OR_SOURCE_NOT_ELIGIBLE',
        })
        self.assertEqual(list_discovery_requests(self.store), [])
        self.assertEqual(self.store.count('worker_operations'), 0)

    def test_preference_without_job_context_ignores_high_scoring_non_source_jobs(self):
        with self.store.engine.begin() as connection:
            template = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == self.job_id)).mappings().one())
            profile = self.store.profile('fixture')
            jobs = []
            matches = []
            for index in range(130):
                jobs.append({
                    **template,
                    'id': f'non-source-job-{index}',
                    'requisition': f'non-source-req-{index}',
                    'attributes': {},
                })
                matches.append({
                    'id': f'non-source-match-{index}',
                    'job_id': f'non-source-job-{index}',
                    'profile_id': profile['id'],
                    'profile_version': profile['version'],
                    'score': 100.0,
                    'missing': [],
                    'components': {},
                })
            connection.execute(m.jobs.insert(), jobs)
            connection.execute(m.matches.insert(), matches)
        response = self.client.put(
            f'/profiles/fixture/company-preferences/{self.company_id}',
            json={'status': 'PREFERRED', 'request_id': 'prefer-cap-starvation'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(
                select(m.company_discovery_requests.c.trigger_job_id)
            ).scalar_one(), self.job_id)

    def test_preference_without_job_context_skips_non_mapping_source_resolution(self):
        with self.store.engine.begin() as connection:
            template = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == self.job_id)).mappings().one())
            template.update(
                id='legacy-source-resolution',
                requisition='legacy-source-resolution-req',
                attributes={**template['attributes'],
                            'source_resolution': 'legacy-stringified-value'},
            )
            connection.execute(m.jobs.insert().values(**template))
            profile = self.store.profile('fixture')
            connection.execute(m.matches.insert().values(
                id='legacy-resolution-match',
                job_id='legacy-source-resolution',
                profile_id=profile['id'],
                profile_version=profile['version'],
                score=100.0,
                missing=[],
                components={},
            ))
        response = self.client.put(
            f'/profiles/fixture/company-preferences/{self.company_id}',
            json={'status': 'PREFERRED', 'request_id': 'prefer-legacy-resolution'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(
                select(m.company_discovery_requests.c.trigger_job_id)
            ).scalar_one(), self.job_id)

    def test_preference_without_job_context_ignores_stale_profile_match(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == self.job_id,
            ).values(profile_version='stale-profile-version'))
        response = self.client.put(
            f'/profiles/fixture/company-preferences/{self.company_id}',
            json={'status': 'PREFERRED', 'request_id': 'prefer-stale-match'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['discovery']['status'], 'NEEDS_ORIGIN_REVIEW')
        with self.store.engine.connect() as connection:
            request = connection.execute(select(m.company_discovery_requests)).mappings().one()
            self.assertEqual(request['trigger_job_id'], self.job_id)
            self.assertIsNone(request['highest_match_score'])

    def test_discovery_failure_rolls_back_no_job_context_preference(self):
        with patch('services.company_discovery.requests.record_discovery_request',
                   side_effect=RuntimeError('Controlled transaction failure')):
            response = self.client.put(
                f'/profiles/fixture/company-preferences/{self.company_id}',
                json={'status': 'PREFERRED', 'request_id': 'prefer-auto-fail'},
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            self.client.get(f'/profiles/fixture/company-preferences/{self.company_id}').json()['status'],
            'NEUTRAL',
        )
        self.assertEqual(list_discovery_requests(self.store), [])

    def test_conflicting_replay_cannot_create_discovery(self):
        first = self.prefer(status='NEUTRAL')
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(self.prefer().status_code, 409)
        self.assertEqual(list_discovery_requests(self.store), [])

    def test_job_context_must_belong_to_selected_company(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(id='another', name='Another', domain=''))
        response = self.client.put('/profiles/fixture/company-preferences/another', json={
            'status': 'PREFERRED', 'request_id': 'wrong-company', 'job_id': self.job_id})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(list_discovery_requests(self.store), [])
        self.assertEqual(self.client.get('/profiles/fixture/company-preferences/another').json()['status'], 'NEUTRAL')

    def test_verified_preference_executes_enrollment_import_and_reload(self):
        record_company_domain(self.store, self.company_id, 'employer.example',
            'FIRST_PARTY_JOB_LINK', ['Controlled original posting evidence'])
        response = self.prefer()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['discovery']['status'], 'QUEUED')
        request = list_discovery_requests(self.store)[0]
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == request['operation_id'])).mappings().one()
        self.assertEqual(operation['params']['trigger_reason'], 'USER_PREFERRED_COMPANY')
        pages = {'/robots.txt': 'User-agent: *\nAllow: /',
            '/': '<a rel="careers" href="/careers">Careers</a>',
            '/careers': '<script src="https://boards.greenhouse.io/embed/job_board/js?for=preferred"></script>'}
        def page(client, url, deadline):
            path = httpx.URL(url).path
            self.assertIn(path, pages)
            return httpx.Response(200, text=pages[path], request=httpx.Request('GET', url))
        def board(adapter, suffix, params=None):
            return {'jobs': [dict(RAW, id=9876, absolute_url='https://job-boards.greenhouse.io/preferred/jobs/9876')]}
        env = {'MJOBS_DATABASE_URL': self.store.url, 'MJOBS_OPERATION_MODE': 'PERSONAL',
            'MJOBS_REDIS_URL': 'redis://127.0.0.1:1/0', 'MJOBS_OUTPUT_DIR': str(Path(self.temp.name) / 'outputs')}
        with patch.dict(os.environ, env), patch.object(PublicCompanyClient, '_request_once', page), \
                patch.object(Greenhouse, '_get', board):
            result = execute_operation(request['operation_id'])
        self.assertEqual(result['status'], 'COMPLETED', result)
        reopened = Store(self.store.url)
        try:
            with reopened.engine.connect() as connection:
                sources = connection.execute(select(m.company_sources).where(
                    m.company_sources.c.tenant == 'preferred')).mappings().all()
                jobs = connection.execute(select(m.jobs).where(m.jobs.c.company_id == self.company_id)).mappings().all()
            self.assertEqual(len(sources), 1)
            self.assertEqual(sources[0]['company_id'], self.company_id)
            self.assertIsNotNone(sources[0]['last_success'])
            self.assertEqual(len(jobs), 2)
            self.assertEqual(list_discovery_requests(reopened)[0]['status'], 'COMPLETED')
        finally:
            reopened.engine.dispose()
        self.assertEqual(self.client.get(self.url).json()['discovery']['status'], 'COMPLETED')
        self.assertTrue(self.prefer().json()['replayed'])
        self.assertEqual(self.store.count('worker_operations'), 1)

    def test_disabled_policy_saves_preference_without_discovery(self):
        profile = deepcopy(PROFILE)
        profile['facts'] = []
        profile['preferences'] = {'company_discovery': {'company_discovery_enabled': False}}
        self.store.save_profile(profile)
        # Recalculate the current version so the selected job is current-visible.
        from services.discovery.matching import recalculate
        recalculate(self.store, 'fixture')
        response = self.prefer()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'PREFERRED')
        self.assertEqual(response.json()['discovery']['status'], 'NOT_QUEUED')
        self.assertEqual(list_discovery_requests(self.store), [])

    def test_committed_retry_survives_removed_match_and_new_invalid_job_is_rejected(self):
        self.assertEqual(self.prefer().status_code, 200)
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.delete())
        retry = self.prefer()
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertTrue(retry.json()['replayed'])
        self.assertEqual(self.prefer('new-intent', job_id='missing-job').status_code, 422)
        self.assertEqual(len(list_discovery_requests(self.store)), 1)

    def test_dead_lettered_discovery_remains_readable_and_replayable(self):
        record_company_domain(self.store, self.company_id, 'employer.example',
            'FIRST_PARTY_JOB_LINK', ['Controlled original posting evidence'])
        self.assertEqual(self.prefer().status_code, 200)
        operation_id = list_discovery_requests(self.store)[0]['operation_id']
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id)
                .values(state='DEAD_LETTERED', error='CONTROLLED_FAILURE'))
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['discovery']['status'], 'DEAD_LETTERED')
        self.assertEqual(self.prefer().status_code, 200)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id)
                .values(state='DISCARDED'))
        self.assertEqual(self.client.get(self.url).json()['discovery']['status'], 'DISCARDED')
        self.assertEqual(self.prefer().status_code, 200)
        self.assertEqual(self.store.count('worker_operations'), 1)

    def test_dismissal_and_neutral_do_not_reopen_public_work(self):
        from services.company_discovery.requests import dismiss_discovery_request
        self.assertEqual(self.prefer().status_code, 200)
        request = list_discovery_requests(self.store)[0]
        dismiss_discovery_request(self.store, request['id'], request['revision'])
        self.assertEqual(self.prefer('neutral', status='NEUTRAL').status_code, 200)
        response = self.prefer('prefer-again')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['discovery']['status'], 'DISMISSED')
        self.assertEqual(self.store.count('worker_operations'), 0)

    def test_discovery_failure_rolls_back_preference_and_retry_can_recover(self):
        with patch('services.company_discovery.requests.record_discovery_request',
                side_effect=RuntimeError('Controlled transaction failure')):
            response = self.prefer()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.client.get(self.url).json()['status'], 'NEUTRAL')
        self.assertEqual(self.prefer().status_code, 200)
        self.assertEqual(len(list_discovery_requests(self.store)), 1)

    def test_hourly_cap_and_other_profile_are_preserved(self):
        profile = deepcopy(PROFILE)
        profile['facts'] = []
        profile['preferences'] = {'company_discovery': {'max_new_company_discoveries_per_hour': 1}}
        self.store.save_profile(profile)
        self.assertEqual(self.prefer().status_code, 200)
        other_profile = deepcopy(PROFILE)
        other_profile.update(id='other', email='other@example.test')
        self.store.save_profile(other_profile)
        other_url = self.url.replace('/fixture/', '/other/')
        self.assertEqual(self.client.get(other_url).json()['status'], 'NEUTRAL')
        self.assertEqual(self.prefer('coalesced').status_code, 200)
        self.assertEqual(len(list_discovery_requests(self.store)), 1)
        source_id = configure_source(self.store, 'second-employer')
        raw = dict(RAW, absolute_url='https://job-boards.greenhouse.io/second-employer/jobs/1234')
        def board(request):
            return httpx.Response(200, json={'jobs': [raw]} if request.url.path.endswith('/jobs')
                else {'name': 'Second Employer'})
        collect_source(self.store, source_id, 'fixture', transport=httpx.MockTransport(board))
        second_company = identity('greenhouse', 'second-employer')
        with self.store.engine.connect() as connection:
            second_job = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.company_id == second_company)).scalar_one()
        response = self.client.put(f'/profiles/fixture/company-preferences/{second_company}', json={
            'status': 'PREFERRED', 'request_id': 'cap-blocked', 'job_id': second_job})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'PREFERRED')
        self.assertEqual(response.json()['discovery']['status'], 'NOT_QUEUED')
        self.assertEqual(len(list_discovery_requests(self.store)), 1)
