"""Link observations belong to one immutable feed candidate, never a mutable URL."""
import hashlib
import json
import unittest
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import event, select, update

from apps.api.application_priority import _qualified_unavailable_application_routes
from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now
from services.company_discovery.domains import record_company_domain
from services.company_discovery.quality import source_quality
from services.discovery.company_feed import import_company_feed_jobs
from tests.integration import test_company_feed_quality as feed_tests
from tests.integration.test_spine import PROFILE


class ApplicationLinkEvidenceTests(unittest.TestCase):
    setUp = feed_tests.CompanyFeedQualityTests.setUp
    tearDown = feed_tests.CompanyFeedQualityTests.tearDown
    _item = feed_tests.CompanyFeedQualityTests._item
    def report(self, item, **changes):
        values = dict(external_key=item['id'],
            raw_sha256=hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False,
                separators=(',', ':'), allow_nan=False).encode()).hexdigest(),
            requested_url='https://employer.example' + item['url'], endpoint=self.endpoint,
            observed_at=now(), final_url='https://employer.example' + item['url'],
            result='ACCURATE', reason='DECLARED_JOB_IDENTITY_MATCH', response_status=200,
            response_sha256='a' * 64, identity_evidence=('DECLARED_IDENTITY_ONLY',))
        return SimpleNamespace(**(values | changes))

    def ingest(self, items, reports):
        return import_company_feed_jobs(self.store, company_id='company', source_id=self.source['id'],
            provider='rss', tenant='tenant', endpoint=self.endpoint, strategy='PUBLIC_JSON',
            items=items, fetch_available=True, link_reports=reports)

    def quality(self):
        with self.store.engine.connect() as c:
            return source_quality(c, company_source_id=self.source['id'], endpoint=self.endpoint)

    def test_unknown_samples_excluded_from_rate_but_visible_and_durable(self):
        items = [dict(self._item(link=f'/jobs/{i}'), id=f'job-{i}') for i in range(7)]
        reports = [self.report(items[0])] + [self.report(item, result='UNKNOWN',
            reason='JOB_IDENTITY_UNPROVEN') for item in items[1:5]]
        self.ingest(items, reports)
        quality = self.quality()
        self.assertEqual(quality['components']['application_link_accuracy'], 100)
        evidence = quality['link_verification']
        self.assertEqual([evidence[key] for key in ('sampled_count', 'accepted_posting_count',
            'conclusive_sample_count', 'accurate_sample_count', 'unknown_sample_count')], [5, 7, 1, 1, 4])
        self.assertEqual(len(evidence['latest']), 5)
        with self.store.engine.connect() as c:
            rows = c.execute(select(m.source_application_link_observations.c.requested_url,
                m.posting_value_candidates.c.application_url, m.posting_snapshots.c.sha256)
                .select_from(m.source_application_link_observations).join(m.posting_value_candidates).join(m.posting_snapshots)).all()
            self.assertEqual(len(rows), 5)
            self.assertTrue(all(row[0] == row[1] for row in rows))
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self.assertEqual(self.quality()['link_verification'], evidence)

    def test_mismatched_snapshot_url_endpoint_or_unaccepted_row_rolls_back(self):
        item = self._item()
        for change in ({'raw_sha256': '0' * 64}, {'requested_url': 'https://employer.example/other'},
                       {'endpoint': 'https://employer.example/other-feed'}, {'external_key': 'missing'},
                       {'observed_at': '2099-01-01T00:00:00Z'}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'LINK_EVIDENCE'):
                self.ingest([item], [self.report(item, **change)])
            self.assertEqual(self.store.count('canonical_jobs'), 0)
            self.assertEqual(self.store.count('source_application_link_observations'), 0)
        with self.store.engine.connect() as c:
            failures = c.execute(select(m.source_quality_observations)).mappings().all()
            self.assertEqual(len(failures), 5)
            self.assertTrue(all(not row['succeeded'] and row['available'] and row['accepted'] is None for row in failures))

    def test_source_success_commits_with_evidence_and_failure_cannot_rewind_it(self):
        from unittest.mock import patch
        item = self._item()
        self.ingest([item], [self.report(item)])
        with self.store.engine.connect() as c:
            last = c.execute(select(m.company_sources.c.last_success)).scalar_one()
            observed = c.execute(select(m.source_quality_observations.c.observed_at)).scalar_one()
            self.assertEqual(last, observed)
        with patch('services.discovery.company_feed.record_link_evidence', side_effect=RuntimeError('synthetic storage failure')):
            with self.assertRaises(RuntimeError):
                self.ingest([item], [self.report(item)])
        with self.store.engine.connect() as c:
            self.assertEqual(c.execute(select(m.company_sources.c.last_success)).scalar_one(), last)
            self.assertEqual(len(c.execute(select(m.source_application_link_observations)).all()), 1)

    def test_repeat_snapshots_keep_separate_observations_without_rewriting_route(self):
        item = self._item()
        self.ingest([item, item], [self.report(item)])
        self.ingest([item], [self.report(item, result='INACCURATE', reason='OBSERVED_HTTP_NOT_FOUND',
                                       response_status=404)])
        quality = self.quality()
        self.assertEqual(quality['components']['application_link_accuracy'], 50)
        self.assertEqual(quality['link_verification']['sampled_count'], 2)
        with self.store.engine.connect() as c:
            self.assertEqual(c.execute(select(m.routes.c.url)).scalar_one(), 'https://employer.example/jobs/1')
            self.assertEqual(len(c.execute(select(m.posting_snapshots)).all()), 1)
        with self.store.engine.begin() as c:
            c.execute(update(m.company_sources).where(m.company_sources.c.id == self.source['id'])
                      .values(endpoint='https://employer.example/new-feed'))
        with self.store.engine.connect() as c:
            quality = source_quality(c, company_source_id=self.source['id'], endpoint='https://employer.example/new-feed')
        self.assertEqual(quality['link_verification']['sampled_count'], 0)
        self.assertIsNone(quality['components']['application_link_accuracy'])

    def test_current_first_party_404_candidate_marks_only_exact_mounted_route_unavailable(self):
        record_company_domain(self.store, 'company', 'employer.example',
                              'VERIFIED_EXISTING_DOMAIN', ['synthetic verified-domain fixture'])
        item = self._item()
        url = 'https://employer.example' + item['url']
        report = self.report(item, requested_url=url, final_url=url,
            result='INACCURATE', reason='OBSERVED_HTTP_NOT_FOUND',
            response_status=404, response_sha256=None)
        self.ingest([item], [report])
        with self.store.engine.connect() as connection:
            job_id = connection.execute(select(m.postings.c.job_id)).scalar_one()
        profile_version = self.store.profile(PROFILE['id'])['version']
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.insert().values(
                id=identity(job_id, PROFILE['id'], profile_version),
                job_id=job_id, profile_id=PROFILE['id'], profile_version=profile_version,
                score=80.0, missing=[], components={},
            ))
        app = create_app(self.store, 'http://127.0.0.1:1', self.root,
                         redis_url='redis://127.0.0.1:1/0', operation_mode='FIXTURE')
        with TestClient(app) as client:
            path = f"/profiles/{PROFILE['id']}/jobs/{job_id}/application-priority"
            with self.store.engine.begin() as connection:
                connection.execute(update(m.source_application_link_observations).values(
                    final_url='https://employer.example/redirect-target'))
            response = client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            factors = {row['key']: row for row in response.json()['factors']}
            self.assertEqual(factors['application_route_state']['status'], 'UNKNOWN')
            with self.store.engine.begin() as connection:
                connection.execute(update(m.source_application_link_observations).values(final_url=url))

            with self.store.engine.begin() as connection:
                connection.execute(update(m.routes).where(m.routes.c.job_id == job_id).values(
                    url='https://employer.example/different-route'))
            response = client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            factors = {row['key']: row for row in response.json()['factors']}
            self.assertEqual(factors['application_route_state']['status'], 'UNKNOWN')
            with self.store.engine.begin() as connection:
                connection.execute(update(m.routes).where(m.routes.c.job_id == job_id).values(url=url))

            response = client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            factors = {row['key']: row for row in response.json()['factors']}
            self.assertEqual(factors['application_route_state']['score'], 0)

            list_params = {"profile_id": PROFILE['id'], "sort": "application_priority", "limit": 10}
            ranked = client.get('/jobs', params=list_params)
            self.assertEqual(ranked.status_code, 200, ranked.text)
            verified_list_score = next(row['application_priority_score']
                for row in ranked.json()['jobs'] if row['id'] == job_id)
            # The request and job fields are identical; only persisted employer
            # source qualification is removed, so the exact same 404 is UNKNOWN.
            with self.store.engine.begin() as connection:
                connection.execute(update(m.company_domains).where(
                    m.company_domains.c.company_id == 'company',
                ).values(verified=False))
            unproven = client.get('/jobs', params=list_params)
            self.assertEqual(unproven.status_code, 200, unproven.text)
            unproven_list_score = next(row['application_priority_score']
                for row in unproven.json()['jobs'] if row['id'] == job_id)
            self.assertLess(verified_list_score, unproven_list_score)
            with self.store.engine.begin() as connection:
                connection.execute(update(m.company_domains).where(
                    m.company_domains.c.company_id == 'company',
                ).values(verified=True))

            statements = []
            def count_evidence_queries(_connection, _cursor, statement, _parameters,
                                       _context, _executemany):
                if any(table in statement for table in (
                        'posting_value_candidates', 'source_application_link_observations',
                        'application_routes', 'company_domains')):
                    statements.append(statement)
            event.listen(self.store.engine, 'before_cursor_execute', count_evidence_queries)
            try:
                with self.store.engine.connect() as connection:
                    job_row = connection.execute(select(m.jobs).where(
                        m.jobs.c.id == job_id)).mappings().one()
                result = _qualified_unavailable_application_routes(self.store, [
                    dict(job_row), {"id": "without-evidence", "company_id": "company", "attributes": {}},
                ])
            finally:
                event.remove(self.store.engine, 'before_cursor_execute', count_evidence_queries)
            self.assertEqual(result, {job_id})
            self.assertEqual(len(statements), 4)

            # A mutable resolver summary cannot elevate an RSS candidate to ATS trust.
            with self.store.engine.begin() as connection:
                job = connection.execute(select(m.jobs).where(m.jobs.c.id == job_id)).mappings().one()
                attributes = dict(job['attributes'])
                summary = dict(attributes['source_resolution'])
                summary['authority'] = 'VERIFIED_ATS'
                attributes['source_resolution'] = summary
                connection.execute(update(m.jobs).where(m.jobs.c.id == job_id).values(
                    attributes=attributes))
            response = client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            factors = {row['key']: row for row in response.json()['factors']}
            self.assertEqual(factors['application_route_state']['status'], 'UNKNOWN')

            # A newer selected candidate without a conclusive negative makes
            # the older 404 evidence stale for this route.
            current_report = self.report(item, requested_url=url, final_url=url,
                response_status=200, response_sha256='b' * 64)
            self.ingest([item], [current_report])
            response = client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            factors = {row['key']: row for row in response.json()['factors']}
            self.assertEqual(factors['application_route_state']['status'], 'UNKNOWN')
