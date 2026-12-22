"""Persisted recompute of automatic company source priority (MJ-REQ-074)."""
import copy
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery import sources
from services.company_discovery.source_priority import recompute_source_priorities, RELEVANT_MATCH_MINIMUM
from services.matching.company_preferences import set_company_preference
from services.tracking.applications import set_application_pipeline_status
from tests.integration.test_spine import PROFILE

AT = datetime(2026, 12, 18, tzinfo=timezone.utc)


class SourcePriorityRecomputeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode('FIXTURE')
        self.store.save_profile(copy.deepcopy(PROFILE))
        self.version = self.store.profile('fixture')['version']
        with self.store.engine.begin() as c:
            upsert(c, m.companies, {'id': 'acme', 'name': 'Acme', 'domain': 'unverified.example'})

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def source(self, portal='eng', **changes):
        return sources.upsert_company_job_source(self.store, **{
            'company_id': 'acme', 'provider': 'rss', 'tenant_identifier': 'acme',
            'career_url': f'https://careers.example/{portal}',
            'feed_url': f'https://careers.example/{portal}/jobs.xml',
            'collection_strategy': 'RSS', 'discovered_automatically': True,
            'confidence': 0.88, **changes})

    def job(self, source, job_id, *, score=None, company='acme', seen='2026-12-15T00:00:00Z', profile='fixture'):
        with self.store.engine.begin() as c:
            upsert(c, m.jobs, {'id': job_id, 'company_id': company, 'requisition': job_id, 'title': 'Engineer',
                'description': 'Python', 'skills': ['Python'], 'location': 'Unknown',
                'remote_type': 'UNKNOWN', 'attributes': {}})
            upsert(c, m.postings, {'id': job_id + '-p', 'job_id': job_id,
                'source': 'company-feed:' + source['id'], 'source_job_id': job_id + '-p',
                'source_url': source['feed_url'], 'application_url': 'https://careers.example/' + job_id,
                'raw': {}, 'fetched_at': seen})
            if score is not None:
                upsert(c, m.matches, {'id': job_id + profile, 'job_id': job_id, 'profile_id': profile,
                    'profile_version': self.version, 'score': score, 'missing': [], 'components': {}})

    def priority(self, source):
        return {row['id']: row['priority'] for row in sources.list_company_source_view(
            self.store, 'fixture')}[source['id']]

    def run_priority(self, **kw):
        return recompute_source_priorities(self.store, 'fixture', at=AT, **kw)

    def test_strong_evidence_promotes_and_records_reason_then_readback_after_reopen(self):
        src = self.source()
        for index in range(5):
            self.job(src, f'j{index}', score=95)
        result = self.run_priority()
        self.assertEqual((result[0]['previous'], result[0]['priority'], result[0]['changed']), ('NORMAL', 'HIGH', True))
        self.assertEqual(self.priority(src), 'HIGH')
        self.assertEqual({row['id']: row['priority'] for row in sources.list_company_job_sources(self.store)}[src['id']], 'NORMAL')
        with self.store.engine.connect() as c:
            event = c.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == src['id'],
                m.audit.c.action == 'COMPANY_SOURCE_PRIORITY_EVALUATED')).scalar_one()
        self.assertEqual((event['previous'], event['value'], event['reason']), ('NORMAL', 'HIGH', 'SCORE_HIGH'))
        self.assertEqual(event['evidence']['signals']['relevant_jobs'], 5)
        self.assertFalse(self.run_priority()[0]['changed'])  # idempotent
        reopened = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        try:
            self.assertEqual({r['id']: r['priority'] for r in sources.list_company_source_view(reopened, 'fixture')}[src['id']], 'HIGH')
        finally:
            reopened.engine.dispose()

    def test_recent_refresh_audit_contributes_new_job_frequency(self):
        src = self.source()
        for index in range(5):
            self.job(src, f'new{index}', seen='2026-12-17T00:00:00Z')
        with self.store.engine.begin() as c:
            upsert(c, m.company_source_profile_priorities, {
                'id': identity('company-source-profile-priority', 'fixture', src['id']),
                'profile_id': 'fixture', 'company_source_id': src['id'], 'priority': 'LOW',
                'score': 1, 'reason': 'SCORE_LOW', 'evidence': {}, 'evaluated_at': AT.isoformat(),
            })
            self.store._audit(c, src['id'], 'COMPANY_SOURCE_REFRESHED', {
                'company_source_id': src['id'], 'new_postings': 5,
            })

        result = self.run_priority()[0]

        self.assertEqual(result['priority'], 'NORMAL')
        with self.store.engine.connect() as c:
            event = c.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == src['id'],
                m.audit.c.action == 'COMPANY_SOURCE_PRIORITY_EVALUATED')).scalar_one()
        signals = event['evidence']['signals']
        self.assertEqual(signals['new_jobs_30d'], 5)
        self.assertEqual(event['evidence']['points']['new_job_frequency'], 15)

    def test_user_pinned_is_sticky_and_unpinned_watched_sources_are_not_ranked(self):
        pinned, watched = self.source('pin'), self.source('watch')
        for src in (pinned, watched):
            for index in range(5):
                self.job(src, f'{src["id"][:6]}{index}', score=95)
        sources.set_company_source_pin(self.store, pinned['id'], pinned=True)
        sources.set_company_source_watch(self.store, watched['id'], watched=True)
        self.assertEqual(self.run_priority(), [])
        self.assertEqual(self.priority(pinned), 'USER_PINNED')
        self.assertNotEqual(self.priority(watched), 'HIGH')

    def test_missing_foreign_profile_and_old_version_evidence_stays_conservative(self):
        src = self.source()
        self.job(src, 'old', score=100)  # score belongs to this profile, will be removed below
        with self.store.engine.begin() as c:
            c.execute(update(m.matches).values(profile_version='old-version'))
            upsert(c, m.companies, {'id': 'other', 'name': 'Other', 'domain': 'o.example'})
        self.job(src, 'foreign-company', score=100, company='other')
        result = self.run_priority()[0]
        self.assertEqual(result['priority'], 'LOW')  # one unscored job, no relevant evidence
        self.assertEqual(self.store.profile('fixture')['id'], 'fixture')

    def test_lone_source_with_no_jobs_stays_normal(self):
        src = self.source()
        result = self.run_priority()[0]
        self.assertEqual((result['priority'], result['reason'], result['changed']), ('NORMAL', 'INSUFFICIENT_EVIDENCE', False))
        self.assertEqual(self.priority(src), 'NORMAL')

    def test_stale_jobs_demote_to_dormant_but_application_activity_prevents_it(self):
        src = self.source()
        self.job(src, 'stale', seen='2026-06-01T00:00:00Z')
        self.assertEqual(self.run_priority()[0]['priority'], 'DORMANT')
        self.assertEqual(self.priority(src), 'DORMANT')

    def test_user_preference_and_interview_outcomes_change_class(self):
        src = self.source()
        self.job(src, 'one')
        set_company_preference(self.store, 'fixture', 'acme', 'PREFERRED', 'r1')
        self.assertEqual(self.priority(src), 'HIGH')
        set_company_preference(self.store, 'fixture', 'acme', 'BLACKLISTED', 'r2')
        self.assertEqual(self.priority(src), 'DORMANT')
        set_company_preference(self.store, 'fixture', 'acme', 'NEUTRAL', 'r3')
        with self.store.engine.begin() as c:
            upsert(c, m.routes, {'id': 'rt', 'job_id': 'one', 'company_id': 'acme', 'provider': 'rss',
                'tenant': 'acme', 'requisition': 'one', 'url': 'https://careers.example/one'})
            upsert(c, m.applications, {'id': 'app', 'job_id': 'one', 'route_id': 'rt', 'profile_id': 'fixture',
                'profile_version': self.version, 'state': 'CONFIRMED', 'target': 'LOCAL', 'fact_ids': [],
                'trace': {}, 'document_version': 1, 'confirmation': None,
                'created_at': '2026-12-01T00:00:00Z', 'submitted_at': '2026-12-01T00:00:00Z'})
        before = self.run_priority()[0]
        self.assertEqual(before['priority'], 'LOW')
        set_application_pipeline_status(self.store, 'fixture', 'app', 'OFFER', 'o1')
        self.assertEqual(self.priority(src), 'NORMAL')
        after = self.run_priority()[0]
        self.assertGreater(after['score'], before['score'])
        self.assertEqual(after['priority'], 'NORMAL')
        self.assertEqual(self.priority(src), 'NORMAL')

    def test_recompute_endpoint_and_view_contract_preserved(self):
        src = self.source()
        for index in range(5):
            self.job(src, f'e{index}', score=95)
        app = create_app(self.store, 'http://127.0.0.1:8090', self.root, operation_mode='FIXTURE')
        with TestClient(app) as client:
            response = client.post('/company-sources/priority/recompute', json={'profile_id': 'fixture'})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['results'][0]['priority'], 'HIGH')
            self.assertEqual(client.post('/company-sources/priority/recompute',
                                         json={'profile_id': 'missing'}).status_code, 404)
            row = client.get('/company-sources/view?profile_id=fixture').json()['company_sources'][0]
            self.assertEqual(row['priority'], 'HIGH')
            response = client.put('/profiles/fixture/company-preferences/acme',
                                  json={'status': 'BLACKLISTED', 'request_id': 'api-blacklist'})
            self.assertEqual(response.status_code, 200, response.text)
            row = client.get('/company-sources/view?profile_id=fixture').json()['company_sources'][0]
            self.assertEqual(row['priority'], 'DORMANT')
        reopened = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        try:
            row = {r['id']: r for r in sources.list_company_source_view(reopened, 'fixture')}[src['id']]
            self.assertEqual(row['priority'], 'DORMANT')
        finally:
            reopened.engine.dispose()

    def test_profile_scoped_priority_and_api_outcome_survive_reopen(self):
        self.store.save_profile({**PROFILE, 'id': 'other', 'name': 'Other Profile',
                                 'email': 'other@example.invalid'})
        src = self.source('profile-scoped')
        self.job(src, 'outcome-job')
        with self.store.engine.begin() as c:
            upsert(c, m.routes, {'id': 'outcome-route', 'job_id': 'outcome-job', 'company_id': 'acme',
                'provider': 'rss', 'tenant': 'acme', 'requisition': 'outcome-job',
                'url': 'https://careers.example/outcome-job'})
            upsert(c, m.applications, {'id': 'outcome-app', 'job_id': 'outcome-job',
                'route_id': 'outcome-route', 'profile_id': 'fixture', 'profile_version': self.version,
                'state': 'CONFIRMED', 'target': 'LOCAL', 'fact_ids': [], 'trace': {},
                'document_version': 1, 'confirmation': None,
                'created_at': '2026-12-01T00:00:00Z', 'submitted_at': '2026-12-01T00:00:00Z'})

        set_company_preference(self.store, 'other', 'acme', 'BLACKLISTED', 'other-blacklist')
        self.run_priority()
        self.assertEqual(self.priority(src), 'LOW')
        self.assertEqual({row['id']: row['priority'] for row in sources.list_company_source_view(
            self.store, 'other')}[src['id']], 'DORMANT')

        app = create_app(self.store, 'http://127.0.0.1:8090', self.root, operation_mode='FIXTURE')
        with TestClient(app) as client:
            response = client.put(
                '/profiles/fixture/applications/outcome-app/tracking/status',
                json={'status': 'OFFER', 'request_id': 'api-offer'},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual({row['id']: row['priority'] for row in sources.list_company_source_view(
                self.store, 'fixture')}[src['id']], 'NORMAL')
            self.assertEqual({row['id']: row['priority'] for row in sources.list_company_source_view(
                self.store, 'other')}[src['id']], 'DORMANT')

        reopened = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        try:
            self.assertEqual({row['id']: row['priority'] for row in sources.list_company_source_view(
                reopened, 'fixture')}[src['id']], 'NORMAL')
            self.assertEqual({row['id']: row['priority'] for row in sources.list_company_source_view(
                reopened, 'other')}[src['id']], 'DORMANT')
        finally:
            reopened.engine.dispose()

    def test_relevance_threshold_boundary(self):
        src = self.source()
        self.job(src, 'edge', score=RELEVANT_MATCH_MINIMUM - 0.01)
        from services.company_discovery.source_priority import gather_source_signals
        with self.store.engine.connect() as c:
            sig = gather_source_signals(c, lambda ids: {}, 'fixture', self.version, [dict(src)], at=AT)
        self.assertEqual(sig[src['id']]['relevant_jobs'], 0)


if __name__ == '__main__':
    unittest.main()
