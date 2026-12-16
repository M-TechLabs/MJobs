"""Observed source authority/quality must decide actual canonical job values."""
import tempfile
from pathlib import Path
import unittest

from sqlalchemy import select, update
from fastapi.testclient import TestClient

from packages.persistence import models as m
from packages.persistence.store import Store, identity, now, upsert
from services.company_discovery.sources import register_ats_tenant, upsert_company_job_source
from services.company_discovery.domains import record_company_domain
from services.company_discovery.quality import record_observation
from services.discovery.company_feed import import_company_feed_jobs
from services.discovery.sources.collect import configure_source, persist_posting
from services.dedupe.source_values import (
    _authority_details, _observed_instant, lock_candidate_job, record_candidate, resolve_job_values,
)
from services.documents.generate import prepare, PreparationError
from services.normalization.jobs import canonical_job_view
from apps.api.main import create_app
from tests.integration.test_spine import PROFILE


class SourceValueResolutionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'values.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode('FIXTURE')
        self.store.save_profile(PROFILE)
        with self.store.engine.begin() as c:
            upsert(c, m.companies, {'id': 'company', 'name': 'Synthetic Employer', 'domain': ''})
        self.rich = self.source('https://rich.example')
        self.sparse = self.source('https://sparse.example')
        self.job_id = identity('company', 'rss', 'company', 'same-role')

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def source(self, origin):
        return upsert_company_job_source(self.store, company_id='company', provider='rss',
            tenant_identifier='company', career_url=origin+'/careers', feed_url=origin+'/jobs.xml',
            collection_strategy='RSS', discovered_automatically=True)

    def collect(self, source, rich, *, title=None, link='/jobs/one'):
        row = {'guid': 'same-role', 'title': title or ('Python Engineer' if rich else 'Sparse role'), 'link': link}
        if rich:
            row.update(description='Python engineering. Salary $90,000 - $110,000 per year. Responsibilities: Build Python engineering systems.', location='Remote - United States')
        return import_company_feed_jobs(self.store, company_id='company', source_id=source['id'],
            provider='rss', tenant='company', endpoint=source['endpoint'], strategy='RSS',
            items=[row], profile_id='fixture', fetch_available=True)

    def test_low_quality_later_import_does_not_replace_rich_job_or_its_match(self):
        self.collect(self.rich, True)
        expected = self.store.job(self.job_id, 'fixture')
        self.collect(self.sparse, False)
        actual = self.store.job(self.job_id, 'fixture')
        for field in ('title','description','skills','location','remote_type','salary_min','salary_max','salary_period'):
            self.assertEqual(actual[field], expected[field], field)
        self.assertEqual(actual['match']['score'], expected['match']['score'])
        self.assertEqual(actual['application_url'], expected['application_url'])
        resolution = actual['attributes']['source_resolution']
        self.assertEqual(resolution['candidate_count'], 2)
        self.assertIn('title', resolution['conflicts'])
        self.assertEqual(resolution['authority'], 'UNKNOWN')
        self.assertEqual(len(actual['postings']), 2)

    def test_reverse_import_order_selects_same_source(self):
        self.collect(self.sparse, False)
        self.collect(self.rich, True)
        job = self.store.job(self.job_id, 'fixture')
        self.assertEqual(job['title'], 'Python Engineer')
        self.assertEqual(job['attributes']['source_resolution']['candidate_count'], 2)

    def test_stale_profile_resolution_witness(self):
        """Stale snapshots cannot create matches; current and historical matches remain durable."""
        historical_import = self.collect(self.rich, True)
        stale_job_id = identity('company', 'rss', 'company', 'stale-only-role')
        stale_import = import_company_feed_jobs(
            self.store, company_id='company', source_id=self.rich['id'], provider='rss',
            tenant='company', endpoint=self.rich['endpoint'], strategy='RSS',
            items=[{'guid': 'stale-only-role', 'title': 'Synthetic stale-only role',
                    'description': 'Synthetic role description.', 'location': 'Remote - United States',
                    'link': '/jobs/stale-only'}], fetch_available=True,
        )
        with self.store.engine.connect() as connection:
            baseline_stale_matches = list(connection.execute(select(m.matches).where(
                m.matches.c.job_id == stale_job_id,
                m.matches.c.profile_id == 'fixture')).mappings())
        self.assertFalse(baseline_stale_matches)
        old_profile = self.store.profile('fixture')
        with self.store.engine.begin() as connection:
            resolve_job_values(connection, self.job_id, at=now(), profile=old_profile)
        with self.store.engine.connect() as connection:
            historical_v1_rows = [dict(row) for row in connection.execute(select(m.matches).where(
                m.matches.c.job_id == self.job_id,
                m.matches.c.profile_id == 'fixture')).mappings()]
        self.assertEqual([row['profile_version'] for row in historical_v1_rows], [old_profile['version']])
        changed = dict(old_profile)
        changed['facts'] = list(old_profile.get('facts') or []) + [{
            'id': 'synthetic-witness-skill', 'text': 'Synthetic witness skill', 'kind': 'skill',
            'source': 'fictional-test-profile', 'verified': True, 'user_approved': True,
            'confidence': 100,
        }]
        self.store.save_profile(changed)
        current = self.store.profile('fixture')
        self.assertNotEqual(old_profile['version'], current['version'])
        with self.store.engine.connect() as connection:
            historical_after_save = dict(connection.execute(select(m.matches).where(
                m.matches.c.job_id == self.job_id,
                m.matches.c.profile_id == 'fixture',
                m.matches.c.profile_version == old_profile['version'])).mappings().one())

        with self.store.engine.begin() as connection:
            resolve_job_values(connection, stale_job_id, at=now(), profile=old_profile)
        stale_job = self.store.job(stale_job_id, 'fixture')
        with self.store.engine.connect() as connection:
            historical_after_stale = dict(connection.execute(select(m.matches).where(
                m.matches.c.id == historical_after_save['id'])).mappings().one())
        with self.store.engine.connect() as connection:
            stale_matches = list(connection.execute(select(m.matches).where(
                m.matches.c.job_id == stale_job_id,
                m.matches.c.profile_id == 'fixture')).mappings())
            stale_events = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == 'fixture',
                m.audit.c.action == 'JOB_DISCOVERED')).mappings()
                if row['payload'].get('job_id') == stale_job_id]
        stale_revisions = stale_job['description_revisions']
        stale_profile_readback = self.store.profile('fixture')

        with self.store.engine.begin() as connection:
            resolve_job_values(connection, stale_job_id, at=now(), profile=current)
        fresh_job = self.store.job(stale_job_id, 'fixture')
        with self.store.engine.connect() as connection:
            historical_after_current = dict(connection.execute(select(m.matches).where(
                m.matches.c.id == historical_after_save['id'])).mappings().one())
        with self.store.engine.connect() as connection:
            matches = list(connection.execute(select(m.matches).where(
                m.matches.c.job_id == stale_job_id,
                m.matches.c.profile_id == 'fixture')).mappings())
            events = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == 'fixture',
                m.audit.c.action == 'JOB_DISCOVERED')).mappings()
                if row['payload'].get('job_id') == stale_job_id]
            imports = list(connection.execute(select(m.postings).where(
                m.postings.c.job_id == stale_job_id)).mappings())
            candidates = list(connection.execute(select(m.posting_value_candidates).where(
                m.posting_value_candidates.c.posting_id.in_([row['id'] for row in imports]))).mappings())

        print({
            'witness': 'stale_profile_resolution',
            'stored_profile_version': stale_profile_readback['version'],
            'stale_input_version': old_profile['version'],
            'current_input_version': current['version'],
            'stale_job': stale_job_id,
            'baseline_stale_match_count': len(baseline_stale_matches),
            'historical_v1_match_versions': [row['profile_version'] for row in historical_v1_rows],
            'historical_match_unchanged': historical_after_save == historical_after_stale == historical_after_current,
            'stale_phase': {'candidate_count': len(candidates), 'revision_count': len(stale_revisions),
                'match_versions': [row['profile_version'] for row in stale_matches],
                'job_discovered_count': len(stale_events)},
            'current_phase': {'match_versions': [row['profile_version'] for row in matches],
                'job_discovered_count': len(events)},
        })

        self.assertTrue(historical_import)
        self.assertTrue(stale_import)
        self.assertEqual(len(imports), 1)
        self.assertTrue(candidates)
        self.assertTrue(stale_revisions)
        self.assertFalse(stale_matches)
        self.assertEqual(historical_after_save['profile_version'], old_profile['version'])
        self.assertEqual(historical_after_stale, historical_after_save)
        self.assertEqual(historical_after_current, historical_after_save)
        self.assertFalse(stale_events)
        self.assertEqual(len(events), 1)
        self.assertEqual(fresh_job['match']['profile_version'], current['version'])
        self.assertEqual({row['profile_version'] for row in matches}, {current['version']})
        self.assertTrue(fresh_job['description_revisions'])

    def test_verified_employer_authority_beats_better_quality_unverified_source(self):
        record_company_domain(self.store, 'company', 'sparse.example', 'FIRST_PARTY_JOB_LINK',
                              ['Synthetic independent first-party evidence'])
        self.collect(self.sparse, False)
        self.collect(self.rich, True)
        job = self.store.job(self.job_id, 'fixture')
        self.assertEqual(job['title'], 'Sparse role')
        self.assertEqual(job['description'], '')
        self.assertIsNone(job['salary_min'])
        self.assertEqual(job['attributes']['source_resolution']['authority'], 'VERIFIED_EMPLOYER')

    def test_freshness_survives_winner_change_and_repeated_source_observations(self):
        record_company_domain(self.store, 'company', 'rich.example', 'FIRST_PARTY_JOB_LINK',
                              ['Synthetic verified employer origin'])
        record_company_domain(self.store, 'company', 'sparse.example', 'FIRST_PARTY_JOB_LINK',
                              ['Synthetic verified employer origin'])

        def collect(source, row):
            return import_company_feed_jobs(
                self.store, company_id='company', source_id=source['id'],
                provider='rss', tenant='company', endpoint=source['endpoint'], strategy='RSS',
                items=[row], fetch_available=True,
            )

        collect(self.rich, {'guid': 'same-role', 'title': 'Moderate role',
                            'location': 'Remote - United States', 'link': '/jobs/one'})
        collect(self.sparse, {'guid': 'same-role', 'title': 'Sparse role', 'link': '/jobs/one'})

        with self.store.engine.connect() as connection:
            postings = {row['source_url']: row['id'] for row in connection.execute(
                select(m.postings).where(m.postings.c.job_id == self.job_id)).mappings()}
        first = self.store.job(self.job_id)
        self.assertEqual(first['attributes']['source_resolution']['selected_posting_id'],
                         postings[self.rich['endpoint']])
        with self.store.engine.connect() as connection:
            initial_observed = [dict(row) for row in connection.execute(
                select(m.posting_value_candidates.c.company_source_id,
                       m.posting_value_candidates.c.observed_at)
                .select_from(m.posting_value_candidates.join(
                    m.postings, m.postings.c.id == m.posting_value_candidates.c.posting_id))
                .where(m.postings.c.job_id == self.job_id)
                .order_by(m.posting_value_candidates.c.observed_at,
                          m.posting_value_candidates.c.id)
            ).mappings()]
        initial_by_source = {}
        for row in initial_observed:
            initial_by_source.setdefault(row['company_source_id'], row['observed_at'])
        self.assertEqual(first['attributes']['first_seen_anywhere'], initial_observed[0]['observed_at'])
        self.assertEqual(first['attributes']['first_seen_first_party'], initial_observed[0]['observed_at'])
        self.assertEqual(first['attributes']['first_seen_by_source'], initial_by_source)
        self.assertEqual(set(initial_by_source), {self.rich['id'], self.sparse['id']})
        self.assertEqual(first['first_seen_anywhere'], initial_observed[0]['observed_at'])
        self.assertEqual(first['first_seen_first_party'], initial_observed[0]['observed_at'])
        self.assertEqual(first['first_seen_by_source'], initial_by_source)

        collect(self.sparse, {
            'guid': 'same-role', 'title': 'Complete role',
            'description': 'Python engineering. Salary $90,000 - $110,000 per year. Responsibilities: Build Python engineering systems.',
            'location': 'Remote - United States', 'link': '/jobs/one',
        })
        resolved = self.store.job(self.job_id)
        self.assertEqual(resolved['attributes']['source_resolution']['selected_posting_id'],
                         postings[self.sparse['endpoint']])

        with self.store.engine.connect() as connection:
            observed = [dict(row) for row in connection.execute(
                select(m.posting_value_candidates.c.company_source_id,
                       m.posting_value_candidates.c.observed_at)
                .select_from(m.posting_value_candidates.join(
                    m.postings, m.postings.c.id == m.posting_value_candidates.c.posting_id))
                .where(m.postings.c.job_id == self.job_id)
                .order_by(m.posting_value_candidates.c.observed_at,
                          m.posting_value_candidates.c.id)
            ).mappings()]
        first_by_source = {}
        for row in observed:
            first_by_source.setdefault(row['company_source_id'], row['observed_at'])
        first_anywhere = observed[0]['observed_at']

        attributes = resolved['attributes']
        self.assertEqual(attributes['first_seen_anywhere'], first_anywhere)
        self.assertEqual(attributes['first_seen_first_party'], first_anywhere)
        self.assertEqual(attributes['first_seen_by_source'], first_by_source)
        self.assertEqual(resolved['first_seen_anywhere'], first_anywhere)
        self.assertEqual(resolved['first_seen_first_party'], first_anywhere)
        self.assertEqual(resolved['first_seen_by_source'], first_by_source)
        self.assertEqual(set(first_by_source), {self.rich['id'], self.sparse['id']})

    def test_later_domain_verification_does_not_reclassify_an_earlier_observation(self):
        self.collect(self.rich, True)
        record_company_domain(self.store, 'company', 'rich.example', 'FIRST_PARTY_JOB_LINK',
                              ['Synthetic verified employer origin'])
        self.collect(self.rich, True, title='Observed after verification')

        with self.store.engine.begin() as connection:
            first_candidate = connection.execute(
                select(m.posting_value_candidates)
                .select_from(m.posting_value_candidates.join(
                    m.postings, m.postings.c.id == m.posting_value_candidates.c.posting_id))
                .where(m.postings.c.job_id == self.job_id)
                .order_by(m.posting_value_candidates.c.observed_at,
                          m.posting_value_candidates.c.id)
            ).mappings().first()
            record_candidate(connection, posting_id=first_candidate['posting_id'],
                company_source_id=first_candidate['company_source_id'],
                observation_id=first_candidate['quality_observation_id'],
                normalized=first_candidate['normalized'])
            resolve_job_values(connection, self.job_id, at=now())

        with self.store.engine.connect() as connection:
            candidate_history = [dict(row) for row in connection.execute(
                select(m.posting_value_candidates.c.observed_at,
                       m.posting_value_candidates.c.first_party_observed)
                .select_from(m.posting_value_candidates.join(
                    m.postings, m.postings.c.id == m.posting_value_candidates.c.posting_id))
                .where(m.postings.c.job_id == self.job_id)
                .order_by(m.posting_value_candidates.c.observed_at,
                          m.posting_value_candidates.c.id)
            ).mappings()]
        job = self.store.job(self.job_id)
        first_anywhere = min(row['observed_at'] for row in candidate_history)
        first_party_times = [row['observed_at'] for row in candidate_history
                             if row['first_party_observed'] is True]
        self.assertEqual(job['attributes']['first_seen_anywhere'], first_anywhere)
        self.assertEqual(job['attributes']['first_seen_first_party'], min(first_party_times))
        self.assertEqual(job['attributes']['first_seen_by_source'], {self.rich['id']: first_anywhere})
        with self.store.engine.connect() as connection:
            first_party_snapshots = [row['first_party_observed'] for row in connection.execute(
                select(m.posting_value_candidates.c.first_party_observed)
                .select_from(m.posting_value_candidates.join(
                    m.postings, m.postings.c.id == m.posting_value_candidates.c.posting_id))
                .where(m.postings.c.job_id == self.job_id)
                .order_by(m.posting_value_candidates.c.observed_at,
                          m.posting_value_candidates.c.id)
            ).mappings()]
        self.assertEqual(sorted(value is True for value in first_party_snapshots), [False, False, True])
        self.assertEqual(job['first_seen_anywhere'], first_anywhere)
        self.assertEqual(job['first_seen_first_party'], min(first_party_times))
        self.assertEqual(job['first_seen_by_source'], {self.rich['id']: first_anywhere})

    def _ats_observation_source(self, provider, tenant, company_id, *, bound):
        from services.discovery.sources.lever import endpoint as lever_endpoint

        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                'id': company_id, 'name': 'Synthetic ATS Company', 'domain': ''})
        collector_id = configure_source(self.store, tenant, provider=provider)
        tenant_record = register_ats_tenant(
            self.store, company_id, provider=provider, tenant_identifier=tenant,
            evidence=['Synthetic employer ATS binding fixture'])
        endpoint = (f'https://boards-api.greenhouse.io/v1/boards/{tenant}/jobs'
                    if provider == 'greenhouse' else lever_endpoint(tenant))
        source = upsert_company_job_source(
            self.store, company_id=company_id, provider=provider, tenant_identifier=tenant,
            career_url='https://rich.example/careers' if bound else None,
            public_api_url=endpoint, collection_strategy='API', enabled=True,
            discovered_automatically=bound, ats_tenant_id=tenant_record['id'])
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == source['id']).values(collector_source_id=collector_id))
            source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source['id'])).mappings().one())
        return source

    def _capture_ats_candidate(self, source, suffix, *, title='Synthetic ATS role'):
        job_id = identity('freshness-ats-job', source['company_id'], suffix)
        posting_id = identity('freshness-ats-posting', source['id'], suffix)
        application_url = f"https://example.test/jobs/{suffix}"
        at = now()
        normalized = {
            'title': title, 'description': 'Fixture only', 'skills': [],
            'location': 'Remote', 'remote_type': 'REMOTE',
            'attributes': {
                'provider': source['provider'], 'tenant': source['tenant'],
                'source_id': source['collector_source_id'] or source['id'],
                'source_endpoint': source['endpoint'],
                'collection_strategy': source['collection_strategy'], 'lifecycle_claim': 'ACTIVE',
            },
            'requisition': suffix,
        }
        with self.store.engine.begin() as connection:
            lock_candidate_job(connection, {
                'id': job_id, 'company_id': source['company_id'], 'requisition': suffix,
                'title': normalized['title'], 'description': normalized['description'],
                'skills': [], 'location': normalized['location'], 'remote_type': 'REMOTE',
                'attributes': {},
            })
            if connection.execute(select(m.routes.c.id).where(
                    m.routes.c.job_id == job_id).limit(1)).first() is None:
                upsert(connection, m.routes, {
                    'id': job_id, 'job_id': job_id, 'company_id': source['company_id'],
                    'provider': source['provider'], 'tenant': source['tenant'],
                    'requisition': suffix, 'url': application_url,
                })
            persist_posting(connection, {
                'id': posting_id, 'job_id': job_id, 'source': source['endpoint'],
                'source_job_id': suffix, 'source_url': source['endpoint'],
                'application_url': application_url, 'raw': {'id': suffix}, 'fetched_at': at,
            })
            observation_source = ({'configured_source_id': source['collector_source_id']}
                                  if source['collector_source_id'] else
                                  {'company_source_id': source['id']})
            observation_id = record_observation(connection, **observation_source,
                source_endpoint=source['endpoint'], observed_at=at, succeeded=True,
                available=True, enumerated=1, accepted=1, completeness_sum=1.0, salary_known=0)
            record_candidate(connection, posting_id=posting_id,
                company_source_id=source['id'], observation_id=observation_id, normalized=normalized)
            candidate = dict(connection.execute(select(m.posting_value_candidates).where(
                m.posting_value_candidates.c.posting_id == posting_id)).mappings().one())
            return {'id': candidate['id'], 'job_id': job_id,
                    'first_party_observed': candidate['first_party_observed']}

    def test_first_party_ats_requires_exact_employer_binding(self):
        native_tenant = 'synthetic-greenhouse-board'
        native_company = identity('greenhouse', native_tenant)
        native = self._ats_observation_source(
            'greenhouse', native_tenant, native_company, bound=False)
        with self.store.engine.connect() as connection:
            authority, _, first_party = _authority_details(connection, native)
        self.assertEqual(authority, 'VERIFIED_ATS')
        self.assertIsNone(first_party)
        self.assertIsNone(self._capture_ats_candidate(
            native, 'native-feed-only')['first_party_observed'])

        record_company_domain(self.store, 'company', 'rich.example', 'FIRST_PARTY_JOB_LINK',
                              ['Synthetic verified employer origin'])
        bound_tenant = 'synthetic-employer-board'
        bound = self._ats_observation_source('greenhouse', bound_tenant, 'company', bound=True)
        with self.store.engine.connect() as connection:
            authority, _, first_party = _authority_details(connection, bound)
        self.assertEqual(authority, 'VERIFIED_ATS')
        self.assertIs(first_party, True)
        self.assertIs(self._capture_ats_candidate(
            bound, 'bound-greenhouse')['first_party_observed'], True)

        with self.store.engine.connect() as connection:
            aggregator = {**self.rich, 'endpoint': 'https://indeed.com/jobs'}
            authority, _, first_party = _authority_details(connection, aggregator)
        self.assertEqual(authority, 'AGGREGATOR')
        self.assertIs(first_party, False)

    def test_first_party_lever_requires_exact_employer_binding(self):
        record_company_domain(self.store, 'company', 'rich.example', 'FIRST_PARTY_JOB_LINK',
                              ['Synthetic verified employer origin'])
        tenant = 'global:synthetic-employer'
        bound = self._ats_observation_source('lever', tenant, 'company', bound=True)
        with self.store.engine.connect() as connection:
            authority, _, first_party = _authority_details(connection, bound)
        self.assertEqual(authority, 'VERIFIED_ATS')
        self.assertIs(first_party, True)
        self.assertIs(self._capture_ats_candidate(
            bound, 'bound-lever')['first_party_observed'], True)

        unbound_tenant = 'global:unbound-employer'
        unbound_company = identity('lever', unbound_tenant)
        unbound = self._ats_observation_source(
            'lever', unbound_tenant, unbound_company, bound=False)
        with self.store.engine.connect() as connection:
            authority, _, first_party = _authority_details(connection, unbound)
        self.assertEqual(authority, 'UNKNOWN')
        self.assertIsNone(first_party)
        self.assertIsNone(self._capture_ats_candidate(
            unbound, 'unbound-lever')['first_party_observed'])

    def test_disabling_native_greenhouse_keeps_historical_authority_for_resolution(self):
        tenant = 'synthetic-disabled-board'
        company_id = identity('greenhouse', tenant)
        native = self._ats_observation_source(
            'greenhouse', tenant, company_id, bound=False)
        native_candidate = self._capture_ats_candidate(native, 'shared-requisition')
        later_source = upsert_company_job_source(
            self.store, company_id=company_id, provider='rss', tenant_identifier='fixture',
            feed_url='https://unverified.example/jobs.xml', collection_strategy='RSS')
        self._capture_ats_candidate(later_source, 'shared-requisition', title='Later unverified title')

        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == native['collector_source_id']).values(enabled=False))
            resolved = resolve_job_values(connection, native_candidate['job_id'], at=now())

        self.assertEqual(resolved['attributes']['source_resolution']['authority'], 'VERIFIED_ATS')
        self.assertEqual(resolved['attributes']['source_resolution']['selected_candidate_id'],
                         native_candidate['id'])
        self.assertEqual(resolved['title'], 'Synthetic ATS role')

    def test_legacy_freshness_fields_are_unknown_without_derived_provenance(self):
        view = canonical_job_view({
            'id': 'legacy-job', 'attributes': {
                'first_seen_at': '2026-01-01T00:00:00+00:00',
                'first_seen_anywhere': '2030-01-01T00:00:00+00:00',
                'first_seen_first_party': '2030-01-01T00:00:00+00:00',
                'first_seen_by_source': 'malformed legacy value',
            },
        })
        self.assertEqual(view['first_seen_at'], '2026-01-01T00:00:00+00:00')
        self.assertIsNone(view['first_seen_anywhere'])
        self.assertIsNone(view['first_seen_first_party'])
        self.assertEqual(view['first_seen_by_source'], {})
        self.assertNotIn('first_seen_anywhere', view['attributes'])
        self.assertNotIn('first_seen_first_party', view['attributes'])
        self.assertNotIn('first_seen_by_source', view['attributes'])

    def test_freshness_comparison_uses_utc_instants_for_mixed_offsets(self):
        self.collect(self.rich, True)
        self.collect(self.sparse, True)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.posting_value_candidates).where(
                m.posting_value_candidates.c.company_source_id == self.rich['id']
            ).values(observed_at='2026-12-01T07:00:00-05:00'))
            connection.execute(update(m.posting_value_candidates).where(
                m.posting_value_candidates.c.company_source_id == self.sparse['id']
            ).values(observed_at='2026-12-01T06:59:00-05:00'))
            resolve_job_values(connection, self.job_id, at=now())
        job = self.store.job(self.job_id)
        expected = '2026-12-01T11:59:00+00:00'
        self.assertEqual(job['first_seen_anywhere'], expected)
        self.assertEqual(job['first_seen_by_source'], {
            self.rich['id']: '2026-12-01T12:00:00+00:00', self.sparse['id']: expected})
        self.assertEqual(_observed_instant('2026-12-01T12:00:00Z'),
                         _observed_instant('2026-12-01T12:00:00+00:00'))

    def test_repeated_source_refresh_keeps_old_normalized_and_raw_evidence(self):
        self.collect(self.rich, True)
        self.collect(self.rich, True, title='Updated Python role')
        job = self.store.job(self.job_id)
        self.assertEqual(job['title'], 'Updated Python role')
        self.assertEqual(len(job['postings']), 1)
        self.assertEqual(len(job['postings'][0]['snapshots']), 2)
        with self.store.engine.connect() as c:
            rows = list(c.execute(select(m.posting_value_candidates)).mappings())
        self.assertEqual({row['normalized']['title'] for row in rows}, {'Python Engineer','Updated Python role'})

    def test_prepared_route_is_frozen_and_explicit_review_required_at_api_and_worker(self):
        self.collect(self.rich, True)
        application_id = prepare(self.store, self.job_id, 'fixture', self.root/'docs')
        old_url = self.store.job(self.job_id)['application_url']
        self.collect(self.rich, True, link='/jobs/revised')
        current = self.store.job(self.job_id)
        resolution = current['attributes']['source_resolution']
        self.assertTrue(resolution['route_review_required'])
        self.assertEqual(resolution['preserved_route_url'], old_url)
        self.assertNotEqual(current['application_url'], old_url)
        self.assertEqual(self.store.applications()[0]['application_url'], old_url)
        with self.assertRaises(PreparationError) as raised:
            prepare(self.store, self.job_id, 'fixture', self.root/'docs')
        self.assertEqual(raised.exception.code, 'APPLICATION_SOURCE_ROUTE_REVIEW_REQUIRED')
        with TestClient(create_app(self.store,'http://127.0.0.1:1',self.root,operation_mode='FIXTURE')) as client:
            response = client.post('/applications', json={'job_id': self.job_id,'profile_id':'fixture','request_id':'route-review'})
            self.assertEqual(response.status_code, 409)
            self.assertEqual(self.store.count('worker_operations'), 0)
        self.assertEqual(prepare(self.store, self.job_id, 'fixture', self.root/'docs',
            route_mode='THIS_ROUTE', route_id=resolution['preserved_route_id']), application_id)
        self.assertEqual(self.store.applications()[0]['application_url'], old_url)

    def test_explicit_route_choice_never_substitutes_a_preferred_alias(self):
        from services.dedupe.routes import plan_application_routes
        rows = [dict(id='requested', company_id='company',provider='unknown',tenant='company',
                     requisition='req',url='https://first.example/req'),
                dict(id='preferred',company_id='company',provider='greenhouse',tenant='company',
                     requisition='req',url='https://job-boards.greenhouse.io/company/jobs/1')]
        plan = plan_application_routes(rows, 'THIS_ROUTE', 'requested')
        self.assertEqual(plan['selected'][0]['preferred_route']['id'], 'requested')
