"""Synthetic SQLite approval for a reviewed monitored source strategy change."""
import copy
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store, identity, now, upsert
from services.company_discovery.domains import record_company_domain
from services.company_discovery.monitoring import (
    approve_source_migration, configure_monitoring, source_version,
)
from services.company_discovery.quality import record_observation
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE


class MonitoredSourceApprovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_url = f"sqlite:///{(Path(self.temp.name) / 'approval.db').as_posix()}"
        self.store = Store(self.db_url)
        self.store.migrate()
        self.store.bind_workspace_mode('PERSONAL')
        self.store.save_profile(copy.deepcopy(PROFILE))
        save_search_profile(self.store, dict(id='all-sources', profile_id='fixture',
            name='All sources', source_ids=[]))
        self.company = identity('approval-company', 'https://approve.example')
        with self.store.engine.begin() as c:
            upsert(c, m.companies, dict(id=self.company, name='Approval Employer', domain=''))
        record_company_domain(self.store, self.company, 'approve.example',
            'VERIFIED_EXISTING_DOMAIN', ['verified employer domain'])
        self.source = upsert_company_job_source(self.store, company_id=self.company,
            provider='rss', tenant_identifier=self.company,
            career_url='https://approve.example/careers',
            feed_url='https://approve.example/jobs.xml', collection_strategy='RSS',
            enabled=True, discovered_automatically=True, confidence=0.88)
        self.monitor = configure_monitoring(self.store, self.source['id'],
            source_version(self.source), 0, 3600)
        with self.store.engine.begin() as c:
            self.observation_id = record_observation(c, company_source_id=self.source['id'],
                source_endpoint=self.source['endpoint'], succeeded=True, available=True,
                enumerated=1, accepted=1, completeness_sum=1.0)
        self.operation_id = identity('approval-operation')
        self.proposal = dict(
            company_source_id=self.source['id'], previous_company_id=self.company,
            previous_provider='rss', previous_tenant=self.company,
            previous_collection_strategy='RSS', previous_career_url=self.source['career_url'],
            previous_endpoint=self.source['endpoint'], provider='json_feed', tenant=self.company,
            proposed_company_id=self.company, proposed_collection_strategy='PUBLIC_JSON',
            careers_url=self.source['career_url'], resolution_evidence=['VERIFIED_DOMAIN_MATCH'],
            verified_domain_match=True, identity_authorization='VERIFIED_DOMAIN_MATCH',
            monitoring_operation_id=self.operation_id, monitoring_revision=1,
            consent_ready=True, proposal_version=1, proposal_state='PENDING',
            source_version=source_version(self.source), monitoring_operation_attempt=1,
            verified_company_id=self.company, verified_tenant=self.company,
            verified_origin='https://approve.example',
            validated_feed_final_url='https://approve.example/jobs-v2.json',
            validated_feed_content_type='application/feed+json',
            validated_feed_sha256=hashlib.sha256(b'validated JSON Feed bytes').hexdigest())
        self.proposal_id = uuid4().hex
        with self.store.engine.begin() as c:
            c.execute(m.operations.insert().values(
                id=self.operation_id, kind='COMPANY_DISCOVER', entity_id=self.company,
                params={'monitoring_source_id': self.source['id'], 'monitoring_revision': 1},
                state='BLOCKED', error='COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED',
                attempt_count=1, updated_at=now()))
            c.execute(m.audit.insert().values(id=self.proposal_id, entity_id=self.source['id'],
                action='COMPANY_SOURCE_MIGRATION_REVIEW', payload=self.proposal, timestamp=now()))
            from sqlalchemy import update
            c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id']).values(
                    rediscovery_operation_id=self.operation_id))
        self.digest = hashlib.sha256(json.dumps(self.proposal, sort_keys=True,
            ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_approval_inserts_distinct_source_and_transfers_policy_once(self):
        result = approve_source_migration(self.store, self.proposal_id, self.digest,
            expected_source_id=self.source['id'], expected_source_version=source_version(self.source),
            monitoring_revision=1, operation_id=self.operation_id, operation_attempt=1,
            approved=True, profile_id='fixture', profile_version=self.store.profile('fixture')['version'])
        self.assertNotEqual(result['replacement_source_id'], self.source['id'])
        with self.store.engine.connect() as c:
            old = dict(c.execute(select(m.company_sources).where(
                m.company_sources.c.id == self.source['id'])).mappings().one())
            old_monitor = dict(c.execute(select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source['id'])).mappings().one())
            new = dict(c.execute(select(m.company_sources).where(
                m.company_sources.c.id == result['replacement_source_id'])).mappings().one())
            new_monitor = dict(c.execute(select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == result['replacement_source_id'])).mappings().one())
            approvals = list(c.execute(select(m.audit).where(
                m.audit.c.action == 'COMPANY_SOURCE_MIGRATION_APPROVED')).mappings())
            retained_observation = c.execute(select(m.source_quality_observations.c.id).where(
                m.source_quality_observations.c.id == self.observation_id,
                m.source_quality_observations.c.company_source_id == self.source['id'])).scalar_one_or_none()
        self.assertFalse(old['enabled'])
        self.assertFalse(old_monitor['enabled'])
        self.assertEqual(old_monitor['status'], 'BLOCKED')
        self.assertEqual(new['collection_strategy'], 'PUBLIC_JSON')
        self.assertTrue(new['enabled'])
        self.assertTrue(new_monitor['enabled'])
        self.assertEqual(new_monitor['poll_interval'], self.monitor['poll_interval'])
        self.assertEqual(len(approvals), 1)
        self.assertEqual(retained_observation, self.observation_id)
        with self.assertRaisesRegex(ValueError, 'ALREADY_APPLIED'):
            approve_source_migration(self.store, self.proposal_id, self.digest,
                expected_source_id=self.source['id'], expected_source_version=source_version(self.source),
                monitoring_revision=1, operation_id=self.operation_id, operation_attempt=1,
                approved=True)

    def test_stale_digest_and_non_personal_mode_have_no_effect(self):
        with self.assertRaisesRegex(ValueError, 'RECEIPT_INVALID'):
            approve_source_migration(self.store, self.proposal_id, '0' * 64,
                expected_source_id=self.source['id'], expected_source_version=source_version(self.source),
                monitoring_revision=1, operation_id=self.operation_id, operation_attempt=1,
                approved=True)
        with self.store.engine.begin() as c:
            from sqlalchemy import update
            c.execute(update(m.workspace_identity).where(m.workspace_identity.c.id == 'workspace')
                      .values(operation_mode='FIXTURE'))
        with self.assertRaisesRegex(ValueError, 'PERSONAL_WORKSPACE_REQUIRED'):
            approve_source_migration(self.store, self.proposal_id, self.digest,
                expected_source_id=self.source['id'], expected_source_version=source_version(self.source),
                monitoring_revision=1, operation_id=self.operation_id, operation_attempt=1,
                approved=True)
        with self.store.engine.connect() as c:
            self.assertEqual(c.execute(select(m.company_sources.c.enabled).where(
                m.company_sources.c.id == self.source['id'])).scalar_one(), True)
            self.assertEqual(c.execute(select(m.company_source_monitoring.c.enabled).where(
                m.company_source_monitoring.c.source_id == self.source['id'])).scalar_one(), True)

    def test_wrong_company_entity_or_monitoring_source_binding_is_rejected(self):
        from sqlalchemy import update

        with self.store.engine.begin() as c:
            c.execute(update(m.operations).where(m.operations.c.id == self.operation_id)
                      .values(entity_id='foreign-company'))
        with self.assertRaisesRegex(ValueError, 'OPERATION_STALE'):
            approve_source_migration(self.store, self.proposal_id, self.digest,
                expected_source_id=self.source['id'],
                expected_source_version=source_version(self.source),
                monitoring_revision=1, operation_id=self.operation_id,
                operation_attempt=1, approved=True)
        with self.store.engine.begin() as c:
            c.execute(update(m.operations).where(m.operations.c.id == self.operation_id)
                      .values(entity_id=self.company,
                              params={'monitoring_source_id': 'foreign-source',
                                      'monitoring_revision': 1}))
        with self.assertRaisesRegex(ValueError, 'OPERATION_STALE'):
            approve_source_migration(self.store, self.proposal_id, self.digest,
                expected_source_id=self.source['id'],
                expected_source_version=source_version(self.source),
                monitoring_revision=1, operation_id=self.operation_id,
                operation_attempt=1, approved=True)
        with self.store.engine.connect() as c:
            self.assertTrue(c.execute(select(m.company_sources.c.enabled).where(
                m.company_sources.c.id == self.source['id'])).scalar_one())

    def test_two_independent_approvals_serialize_and_preserve_history_and_sibling(self):
        sibling = upsert_company_job_source(self.store, company_id=self.company,
            provider='rss', tenant_identifier=self.company,
            career_url='https://approve.example/other-careers',
            feed_url='https://approve.example/other-jobs.xml', collection_strategy='RSS',
            enabled=True, discovered_automatically=True, confidence=0.88)
        sibling_monitor = configure_monitoring(self.store, sibling['id'],
            source_version(sibling), 0, 5400)
        sibling_source_version = source_version(sibling)
        gate = threading.Barrier(2)
        outcomes = []
        outcomes_lock = threading.Lock()

        def approve_independently():
            other_store = Store(self.db_url)
            try:
                gate.wait(timeout=5)
                result = approve_source_migration(other_store, self.proposal_id, self.digest,
                    expected_source_id=self.source['id'],
                    expected_source_version=source_version(self.source),
                    monitoring_revision=1, operation_id=self.operation_id,
                    operation_attempt=1, approved=True)
                outcome = ('approved', result)
            except Exception as failure:  # Capture both thread outcomes for assertions.
                outcome = ('rejected', str(failure))
            finally:
                other_store.engine.dispose()
            with outcomes_lock:
                outcomes.append(outcome)

        threads = [threading.Thread(target=approve_independently) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(sum(outcome[0] == 'approved' for outcome in outcomes), 1, outcomes)
        rejected = [outcome[1] for outcome in outcomes if outcome[0] == 'rejected']
        self.assertEqual(rejected, ['MONITOR_REPLACEMENT_ALREADY_APPLIED'])

        self.store.engine.dispose()
        self.store = Store(self.db_url)
        with self.store.engine.connect() as c:
            replacements = list(c.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == self.company,
                m.company_sources.c.collection_strategy == 'PUBLIC_JSON')).mappings())
            approvals = list(c.execute(select(m.audit).where(
                m.audit.c.action == 'COMPANY_SOURCE_MIGRATION_APPROVED')).mappings())
            observation = c.execute(select(m.source_quality_observations.c.id).where(
                m.source_quality_observations.c.id == self.observation_id,
                m.source_quality_observations.c.company_source_id == self.source['id']
            )).scalar_one_or_none()
            old = c.execute(select(m.company_sources.c.enabled).where(
                m.company_sources.c.id == self.source['id'])).scalar_one()
            old_monitor = c.execute(select(m.company_source_monitoring.c.enabled).where(
                m.company_source_monitoring.c.source_id == self.source['id'])).scalar_one()
            sibling_after = dict(c.execute(select(m.company_sources).where(
                m.company_sources.c.id == sibling['id'])).mappings().one())
            sibling_monitor_after = dict(c.execute(select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == sibling['id'])).mappings().one())
        self.assertEqual(len(replacements), 1)
        self.assertEqual(len(approvals), 1)
        self.assertEqual(observation, self.observation_id)
        self.assertFalse(old)
        self.assertFalse(old_monitor)
        self.assertEqual(source_version(sibling_after), sibling_source_version)
        self.assertEqual(sibling_monitor_after['revision'], sibling_monitor['revision'])
        self.assertTrue(sibling_monitor_after['enabled'])
        self.assertEqual(sibling_monitor_after['status'], sibling_monitor['status'])


if __name__ == '__main__':
    unittest.main()
