"""Source quality, rather than recency, selects equal-authority duplicate values."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.sources import upsert_company_job_source
from services.dedupe.source_values import resolve_job_values
from services.discovery.company_feed import import_company_feed_jobs
from tests.integration.test_spine import PROFILE


class SourceQualityDuplicateChoiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'quality-choice.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode('FIXTURE')
        self.store.save_profile(PROFILE)
        self.company_id = 'quality-choice-company'
        self.job_id = identity(self.company_id, 'rss', self.company_id, 'same-role')
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                'id': self.company_id, 'name': 'Synthetic Quality Employer', 'domain': ''})
        self.rich = self._source('rich')
        self.sparse = self._source('sparse')

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _source(self, name):
        origin = f'https://{name}.quality-choice.example'
        return upsert_company_job_source(
            self.store, company_id=self.company_id, provider='rss',
            tenant_identifier=self.company_id, career_url=origin + '/careers',
            feed_url=origin + '/jobs.xml', collection_strategy='RSS',
            discovered_automatically=True)

    def _collect(self, source, *, title):
        return import_company_feed_jobs(
            self.store, company_id=self.company_id, source_id=source['id'],
            provider='rss', tenant=self.company_id, endpoint=source['endpoint'],
            strategy='RSS', items=[{'guid': 'same-role', 'title': title,
                                    'description': title + ' description',
                                    'location': 'Remote - United States',
                                    'link': '/jobs/same-role'}],
            profile_id='fixture', fetch_available=True)

    def _set_quality(self, source, *, high, observed_at):
        metrics = ({
            'succeeded': True, 'available': True, 'enumerated': 10, 'accepted': 10,
            'completeness_sum': 10.0, 'salary_known': 10,
            'links_checked': 10, 'links_accurate': 10,
        } if high else {
            'succeeded': True, 'available': False, 'enumerated': 10, 'accepted': 1,
            'completeness_sum': 0.0, 'salary_known': 0,
            'links_checked': 1, 'links_accurate': 0,
        })
        with self.store.engine.begin() as connection:
            observation = connection.execute(select(m.source_quality_observations.c.id).where(
                m.source_quality_observations.c.company_source_id == source['id'])).scalar_one()
            connection.execute(update(m.source_quality_observations).where(
                m.source_quality_observations.c.id == observation).values(
                    observed_at=observed_at, **metrics))
            connection.execute(update(m.posting_value_candidates).where(
                m.posting_value_candidates.c.quality_observation_id == observation).values(
                    observed_at=observed_at))

    def _resolve(self, at):
        with self.store.engine.begin() as connection:
            job = resolve_job_values(connection, self.job_id, at=at, seen_at=at)
            return job['title'], job['attributes']['source_resolution']

    def test_quality_breaks_equal_authority_equal_recency_tie_and_swaps_when_reset(self):
        self._collect(self.rich, title='Rich authoritative values')
        self._collect(self.sparse, title='Sparse alternate values')
        observed_at = '2026-12-12T12:00:00+00:00'
        evaluated_at = datetime(2026, 12, 13, 12, tzinfo=timezone.utc).isoformat()

        # Hold both candidates at identical recency and unknown source authority.
        self._set_quality(self.rich, high=True, observed_at=observed_at)
        self._set_quality(self.sparse, high=False, observed_at=observed_at)
        rich_wins, resolution = self._resolve(evaluated_at)
        self.assertEqual(rich_wins, 'Rich authoritative values')
        self.assertEqual(resolution['effective_quality'], max(
            row['quality']['score'] * row['quality']['coverage'] / 100
            for row in resolution['candidates']))
        self.assertEqual({row['authority'] for row in resolution['candidates']}, {'UNKNOWN'})
        self.assertEqual({row['observed_at'] for row in resolution['candidates']}, {observed_at})
        self.assertEqual(resolution['candidate_count'], 2)

        # Swap only the tied sources' measured quality; recency and authority stay fixed.
        self._set_quality(self.rich, high=False, observed_at=observed_at)
        self._set_quality(self.sparse, high=True, observed_at=observed_at)
        sparse_wins, reversed_resolution = self._resolve(evaluated_at)
        self.assertEqual(sparse_wins, 'Sparse alternate values')
        self.assertEqual(reversed_resolution['effective_quality'], max(
            row['quality']['score'] * row['quality']['coverage'] / 100
            for row in reversed_resolution['candidates']))
        self.assertEqual({row['authority'] for row in reversed_resolution['candidates']}, {'UNKNOWN'})
        self.assertEqual({row['observed_at'] for row in reversed_resolution['candidates']}, {observed_at})


if __name__ == '__main__':
    unittest.main()
