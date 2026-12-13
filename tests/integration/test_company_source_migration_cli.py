"""Local source-migration CLI over a temporary synthetic SQLite store only."""
import io
import os

from sqlalchemy import select

from cli.company_source_migration import main
from packages.persistence import models as m
from services.company_discovery.monitoring import source_version
from tests.integration.test_monitored_source_approval_297 import MonitoredSourceApprovalTests


class CompanySourceMigrationCLITests(MonitoredSourceApprovalTests):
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
