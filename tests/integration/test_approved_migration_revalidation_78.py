"""Issue 78: revalidate a reviewed replacement through the ordinary worker."""
import unittest

import httpx
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.monitoring import schedule_company_sources
import tests.integration.test_monitored_source_replacement_297 as fixture


class ApprovedMigrationRevalidation78Tests(unittest.TestCase):
    # Reuse the isolated SQLite employer fixture without collecting its other tests.
    setUp = fixture.MonitoredSourceReplacementTests.setUp
    tearDown = fixture.MonitoredSourceReplacementTests.tearDown
    _run_with_fetch = fixture.MonitoredSourceReplacementTests._run_with_fetch
    _monitor = staticmethod(fixture.MonitoredSourceReplacementTests._monitor)
    _operation = staticmethod(fixture.MonitoredSourceReplacementTests._operation)
    _source = staticmethod(fixture.MonitoredSourceReplacementTests._source)
    _migration_audits = staticmethod(fixture.MonitoredSourceReplacementTests._migration_audits)
    _v2_rediscovery_fetch = fixture.MonitoredSourceReplacementTests._v2_rediscovery_fetch

    def _approve_migration_from_cli(self, source_id, proposal_id, proposal, operation_id,
                                    original_source, old_job, old_observation):
        fixture.MonitoredSourceReplacementTests._approve_migration_from_cli(
            self, source_id, proposal_id, proposal, operation_id,
            original_source, old_job, old_observation)
        with self.store.engine.connect() as connection:
            approval = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == source_id,
                m.audit.c.action == 'COMPANY_SOURCE_MIGRATION_APPROVED')).mappings().one()
            replacement_id = approval['payload']['replacement_source_id']

        scheduled = schedule_company_sources(self.store)['scheduled']
        self.assertEqual([item['source_id'] for item in scheduled], [replacement_id])
        discovery_fetch = self._v2_rediscovery_fetch(
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">')
        def fetch(url, deadline):
            request = httpx.Request('GET', url)
            if request.url.path == '/jobs/v2-role':
                return httpx.Response(200, text='<html>No structured identity</html>', request=request)
            return discovery_fetch(url, deadline)
        result = self._run_with_fetch(scheduled[0]['operation_id'], fetch)
        self.assertEqual(result['status'], 'COMPLETED', result)
        self.store.engine.dispose()
        self.store = Store(self.url)
        self.assertEqual(self._monitor(self.store, replacement_id)['status'], 'HEALTHY')
        self.assertFalse(self._source(self.store, source_id)['enabled'])
        with self.store.engine.connect() as connection:
            self.assertIsNotNone(connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.id == old_job['id'])).first())
            self.assertIsNotNone(connection.execute(select(m.source_quality_observations.c.id).where(
                m.source_quality_observations.c.company_source_id == replacement_id,
                m.source_quality_observations.c.succeeded.is_(True))).first())
            self.assertEqual(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == source_id,
                m.audit.c.action == 'COMPANY_SOURCE_MIGRATION_APPROVED')).scalar_one(), approval['id'])

    test_reviewed_replacement_revalidates_after_restart = (
        fixture.MonitoredSourceReplacementTests.
        test_verified_rss_to_json_rediscovery_is_approved_from_durable_cli_receipt
    )
