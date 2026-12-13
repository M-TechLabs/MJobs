"""Local source-migration CLI over a temporary synthetic SQLite store only."""
import io
import json
import os
from uuid import uuid4

from sqlalchemy import select, update

from cli.company_source_migration import main
from packages.persistence import models as m
from services.company_discovery.monitoring import source_version
from tests.integration.test_monitored_source_approval_297 import MonitoredSourceApprovalTests


class CompanySourceMigrationCLITests(MonitoredSourceApprovalTests):
    def test_list_surfaces_only_current_same_source_unapplied_receipts(self):
        old_env = os.environ.get('MJOBS_DATABASE_URL')
        os.environ['MJOBS_DATABASE_URL'] = self.db_url
        stale = {**self.proposal, 'source_version': '0' * 64}
        foreign = dict(self.proposal)
        ineligible = {**self.proposal, 'proposal_state': 'DISMISSED'}
        invalid_hash = {**self.proposal, 'validated_feed_sha256': 'x' * 64}
        applied_id = uuid4().hex
        with self.store.engine.begin() as c:
            for payload, entity_id in ((stale, self.source['id']),
                                       (foreign, 'another-source'),
                                       (ineligible, self.source['id']),
                                       (invalid_hash, self.source['id'])):
                c.execute(m.audit.insert().values(id=uuid4().hex, entity_id=entity_id,
                    action='COMPANY_SOURCE_MIGRATION_REVIEW', payload=payload,
                    timestamp='2026-12-13T08:00:00+00:00'))
            c.execute(m.audit.insert().values(id=applied_id, entity_id=self.source['id'],
                action='COMPANY_SOURCE_MIGRATION_REVIEW', payload=self.proposal,
                timestamp='2026-12-13T08:01:00+00:00'))
            c.execute(m.audit.insert().values(id=uuid4().hex, entity_id=self.source['id'],
                action='COMPANY_SOURCE_MIGRATION_APPROVED',
                payload={'proposal_id': applied_id}, timestamp='2026-12-13T08:02:00+00:00'))
        try:
            output, errors = io.StringIO(), io.StringIO()
            self.assertEqual(main(['list', '--limit', '10'], output=output, errors=errors), 0)
            result = json.loads(output.getvalue())
            self.assertEqual([row['proposal_id'] for row in result['proposals']],
                             [self.proposal_id])
            self.assertEqual(result['proposals'][0]['source_id'], self.source['id'])
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == self.operation_id
                ).values(entity_id='foreign-company'))
            output = io.StringIO()
            self.assertEqual(main(['list', '--limit', '10'], output=output, errors=errors), 0)
            self.assertEqual(json.loads(output.getvalue())['proposals'], [])
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == self.operation_id
                ).values(entity_id=self.company))
            self.assertEqual(main(['list', '--limit', '0'], output=io.StringIO(),
                                  errors=errors), 2)
            self.assertIn('MIGRATION_LIST_LIMIT_INVALID', errors.getvalue())
            with self.store.engine.begin() as connection:
                connection.execute(update(m.company_domains).where(
                    m.company_domains.c.company_id == self.source['company_id']
                ).values(verified=False))
            output = io.StringIO()
            self.assertEqual(main(['list'], output=output, errors=errors), 0)
            self.assertEqual(json.loads(output.getvalue())['proposals'], [])
        finally:
            if old_env is None:
                os.environ.pop('MJOBS_DATABASE_URL', None)
            else:
                os.environ['MJOBS_DATABASE_URL'] = old_env

    def test_inspect_confirmation_approve_and_replay(self):
        old_env = os.environ.get('MJOBS_DATABASE_URL')
        os.environ['MJOBS_DATABASE_URL'] = self.db_url
        try:
            output, errors = io.StringIO(), io.StringIO()
            common = ['--source-id', self.source['id'], '--proposal-id', self.proposal_id]
            self.assertEqual(main(['inspect', *common], output=output, errors=errors), 0)
            self.assertIn(self.digest, output.getvalue())
            self.assertIn('PENDING_REVIEW', output.getvalue())
            missing = io.StringIO()
            self.assertEqual(main(['inspect', '--source-id', self.source['id'],
                '--proposal-id', 'missing-proposal'], output=io.StringIO(), errors=missing), 2)
            self.assertIn('MIGRATION_PROPOSAL_NOT_FOUND', missing.getvalue())
            approve = ['approve', *common,
                '--source-version', source_version(self.source),
                '--proposal-sha256', self.digest,
                '--monitoring-revision', '1', '--operation-id', self.operation_id,
                '--operation-attempt', '1']
            self.assertEqual(main(approve, input_fn=lambda _prompt: 'no',
                output=io.StringIO(), errors=errors), 2)
            stale = list(approve)
            stale[stale.index('--source-version') + 1] = '0' * 64
            self.assertEqual(main(stale, input_fn=lambda prompt: f'approve {self.proposal_id}',
                output=io.StringIO(), errors=errors), 2)
            with self.store.engine.connect() as c:
                self.assertTrue(c.execute(select(m.company_sources.c.enabled).where(
                    m.company_sources.c.id == self.source['id'])).scalar_one())
            self.assertEqual(main(approve, input_fn=lambda prompt: f'approve {self.proposal_id}',
                output=io.StringIO(), errors=errors), 0)
            self.assertEqual(main(approve, input_fn=lambda prompt: f'approve {self.proposal_id}',
                output=io.StringIO(), errors=errors), 2)
            with self.store.engine.connect() as c:
                self.assertFalse(c.execute(select(m.company_sources.c.enabled).where(
                    m.company_sources.c.id == self.source['id'])).scalar_one())
        finally:
            if old_env is None:
                os.environ.pop('MJOBS_DATABASE_URL', None)
            else:
                os.environ['MJOBS_DATABASE_URL'] = old_env
