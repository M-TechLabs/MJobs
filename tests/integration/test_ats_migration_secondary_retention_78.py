"""Issue #78 / MJ-REQ-077: secondary Lever enrollment retention after restart."""
import unittest
from unittest.mock import patch

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.sources import list_company_job_sources
from services.discovery.sources.collect import collect_source
from services.discovery.sources.lever import Lever
import tests.integration.test_ats_migration_retention as retention


class SecondaryEnrollmentRetention78Tests(unittest.TestCase):
    setUp = retention.ATSMigrationRetentionTests.setUp
    tearDown = retention.ATSMigrationRetentionTests.tearDown
    _enroll_prior_greenhouse_source = (
        retention.ATSMigrationRetentionTests._enroll_prior_greenhouse_source
    )
    _snapshot_greenhouse_history = (
        retention.ATSMigrationRetentionTests._snapshot_greenhouse_history
    )
    _assert_preserved_history = (
        retention.ATSMigrationRetentionTests._assert_preserved_history
    )
    _run_discovery = retention.ATSMigrationRetentionTests._run_discovery
    _fetch_page = retention.ATSMigrationRetentionTests._fetch_page
    _patch_fetch = retention.ATSMigrationRetentionTests._patch_fetch
    _greenhouse_get = retention.ATSMigrationRetentionTests._greenhouse_get
    _lever_get = retention.ATSMigrationRetentionTests._lever_get

    def test_unbound_secondary_lever_enrollment_remains_collectable_after_store_reopen_without_touching_prior_history(self):
        gh_source = self._enroll_prior_greenhouse_source()
        before = self._snapshot_greenhouse_history(self.store, gh_source)
        self.pages["/careers"] = (
            200,
            {},
            '<a href="https://jobs.lever.co/example">Open jobs</a>',
        )
        secondary = self._run_discovery(
            "KNOWN_SOURCE_BROKEN",
            request_id="secondary-lever-restart",
        )
        self.assertEqual(secondary["status"], "COMPLETED", secondary)

        self.store.engine.dispose()
        reopened = Store(self.url)
        try:
            sources = list_company_job_sources(reopened, "canonical-employer")
            self.assertEqual({row["provider"] for row in sources}, {"greenhouse", "lever"})
            lever = next(row for row in sources if row["provider"] == "lever")
            self.assertTrue(lever["enabled"])
            self.assertEqual(lever["confidence"], 0.99)
            self.assertEqual(lever["collection_strategy"], "API")
            self._assert_preserved_history(
                reopened, gh_source, before, exact_jobs=False
            )

            self.lever_jobs.append(
                {
                    "id": "00000000-0000-0000-0000-000000000202",
                    "text": "Replacement Infrastructure Engineer",
                    "description": "<p>Distributed Go infrastructure role. Full-time.</p>",
                    "categories": {
                        "location": "Remote, United States",
                        "commitment": "Full-time",
                    },
                    "workplaceType": "remote",
                    "hostedUrl": "https://jobs.lever.co/example/00000000-0000-0000-0000-000000000202",
                    "applyUrl": "https://jobs.lever.co/example/00000000-0000-0000-0000-000000000202/apply",
                }
            )
            with reopened.engine.begin() as connection:
                connection.execute(
                    update(m.job_sources)
                    .where(m.job_sources.c.id == lever["collector_source_id"])
                    .values(
                        last_attempt="2000-01-01T00:00:00+00:00",
                        backoff_until=None,
                    )
                )
            with patch.object(
                Lever,
                "_get",
                lambda adapter, suffix, params=None: self._lever_get(
                    adapter, suffix, params
                ),
            ):
                collect_source(reopened, lever["collector_source_id"], "fixture")

            self._assert_preserved_history(
                reopened, gh_source, before, exact_jobs=False
            )
            with reopened.engine.connect() as connection:
                jobs = list(
                    connection.execute(
                        select(m.jobs).where(
                            m.jobs.c.company_id == "canonical-employer"
                        )
                    ).mappings()
                )
                lever_after = dict(
                    connection.execute(
                        select(m.company_sources).where(
                            m.company_sources.c.id == lever["id"]
                        )
                    ).mappings().one()
                )
            self.assertTrue(before["job_ids"].issubset({row["id"] for row in jobs}))
            self.assertIn(
                "00000000-0000-0000-0000-000000000202",
                {row["requisition"] for row in jobs},
            )
            self.assertEqual(lever_after["provider"], "lever")
            self.assertEqual(lever_after["tenant"], "global:example")
            self.assertEqual(lever_after["collection_strategy"], "API")
            self.assertTrue(lever_after["enabled"])
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
