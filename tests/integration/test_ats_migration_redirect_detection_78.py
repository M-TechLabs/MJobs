"""Issue #78 / MJ-REQ-077: review-only ATS detection from a blocked career redirect.

The requirement's migration sequence starts with a source whose career URL
redirects before Workday is detected.  Bounded discovery must still never follow
a cross-origin redirect, but a denied redirect to a canonical public ATS URL is
itself durable, reviewable detection evidence.  The prior source and all of its
history stay intact; no destination is fetched and no replacement is enrolled.
"""
import json
import unittest

import httpx
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.flywheel import discover_company_source
from services.company_discovery.public_client import PublicCompanyClient, PublicFetchError
from services.company_discovery.sources import list_company_job_sources
import tests.integration.test_ats_migration_retention as retention
import tests.integration.test_monitored_source_change_297 as monitored


WORKDAY_REDIRECT = (
    "https://acme.wd5.myworkdayjobs.com/en-US/careers?utm_source=secret_ref"
)


class ATSMigrationRedirectDetection78Tests(unittest.TestCase):
    """A bound rediscovery redirecting to Workday records review evidence only."""

    setUp = retention.ATSMigrationRetentionTests.setUp
    tearDown = retention.ATSMigrationRetentionTests.tearDown
    _greenhouse_get = retention.ATSMigrationRetentionTests._greenhouse_get
    _lever_get = retention.ATSMigrationRetentionTests._lever_get
    _patch_fetch = retention.ATSMigrationRetentionTests._patch_fetch
    _run_discovery = retention.ATSMigrationRetentionTests._run_discovery
    _enroll_prior_greenhouse_source = (
        retention.ATSMigrationRetentionTests._enroll_prior_greenhouse_source
    )
    _snapshot_greenhouse_history = (
        retention.ATSMigrationRetentionTests._snapshot_greenhouse_history
    )
    _assert_retained_source_matches = (
        retention.ATSMigrationRetentionTests._assert_retained_source_matches
    )
    _assert_preserved_history = (
        retention.ATSMigrationRetentionTests._assert_preserved_history
    )

    def setUp(self):
        retention.ATSMigrationRetentionTests.setUp(self)
        self.requests = []

    def _fetch_page(self, _client, url, _deadline):
        self.requests.append(url)
        request = httpx.Request("GET", url)
        entry = self.pages.get(request.url.path)
        if entry is None:
            return httpx.Response(404, request=request)
        status, headers, body = entry
        return httpx.Response(status, headers=headers, text=body, request=request)

    def _workday_reviews(self, store):
        with store.engine.connect() as connection:
            rows = list(
                connection.execute(
                    select(m.audit)
                    .where(
                        m.audit.c.entity_id == "canonical-employer",
                        m.audit.c.action == "COMPANY_ATS_DETECTION_REVIEW",
                    )
                    .order_by(m.audit.c.timestamp, m.audit.c.id)
                ).mappings()
            )
        return [row for row in rows if row["payload"].get("provider") == "workday"]

    def test_bound_greenhouse_rediscovery_redirect_to_workday_records_detection_without_fetch_or_mutation(self):
        gh_source = self._enroll_prior_greenhouse_source()
        before = self._snapshot_greenhouse_history(self.store, gh_source)
        self.requests.clear()
        self.pages["/careers"] = (
            302,
            {"location": WORKDAY_REDIRECT},
            "",
        )

        with self._patch_fetch():
            client = PublicCompanyClient(self.candidate["company_website"])
            try:
                with self.assertRaisesRegex(PublicFetchError, "REDIRECT_BLOCKED"):
                    discover_company_source(
                        self.store,
                        self.candidate,
                        client,
                        profile_id="fixture",
                        preserve_source_id=gh_source["id"],
                    )
            finally:
                client.close()

        self.assertEqual(
            self.requests,
            [
                "https://employer.example/robots.txt",
                "https://employer.example/",
                "https://employer.example/careers",
            ],
        )
        reviews = self._workday_reviews(self.store)
        self.assertEqual(len(reviews), 1, reviews)
        payload = reviews[0]["payload"]
        self.assertEqual(payload["status"], "MATCH")
        self.assertEqual(payload["provider"], "workday")
        self.assertIn("REDIRECT_HOSTNAME", payload["evidence"])
        self.assertFalse(payload["application_supported"])
        self.assertEqual(payload["visible_careers_url"], "https://employer.example/careers")
        self.assertEqual(
            {candidate["provider"] for candidate in payload["candidates"]},
            {"workday"},
        )
        self.assertEqual(
            payload["redirect_detection"],
            {
                "provider": "workday",
                "tenant": "acme",
                "verified": False,
                "destination_fetched": False,
            },
        )
        self.assertEqual(payload["company_source_id"], gh_source["id"])
        serialized = json.dumps(payload)
        for excluded in ("secret_ref", "utm_source", "myworkdayjobs"):
            self.assertNotIn(excluded, serialized)

        self.store.engine.dispose()
        reopened = Store(self.url)
        try:
            sources = list_company_job_sources(reopened, "canonical-employer")
            self.assertEqual(len(sources), 1)
            self._assert_retained_source_matches(sources[0], gh_source)
            self._assert_preserved_history(reopened, gh_source, before)
            with reopened.engine.connect() as connection:
                tenants = list(
                    connection.execute(
                        select(m.company_ats_tenants).where(
                            m.company_ats_tenants.c.company_id == "canonical-employer"
                        )
                    ).mappings()
                )
                collectors = list(connection.execute(select(m.job_sources)).mappings())
            self.assertEqual([row["provider"] for row in tenants], ["greenhouse"])
            self.assertEqual([row["provider"] for row in collectors], ["greenhouse"])
        finally:
            reopened.engine.dispose()


class MonitoredFeedRedirectDetection78Tests(unittest.TestCase):
    """A monitored source career redirect records Workday detection while queueing rediscovery."""

    setUp = monitored.MonitoredSourceChangeIsolationTests.setUp
    tearDown = monitored.MonitoredSourceChangeIsolationTests.tearDown
    _refresh_primary = monitored.MonitoredSourceChangeIsolationTests._refresh_primary

    @staticmethod
    def _monitor(store, source_id):
        with store.engine.connect() as connection:
            return dict(
                connection.execute(
                    select(m.company_source_monitoring).where(
                        m.company_source_monitoring.c.source_id == source_id
                    )
                ).mappings().one()
            )

    def _reviews(self, store):
        with store.engine.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    select(m.audit).where(
                        m.audit.c.entity_id == self.primary_company,
                        m.audit.c.action == "COMPANY_ATS_DETECTION_REVIEW",
                    )
                ).mappings()
            ]

    def test_monitored_career_redirect_to_workday_records_detection_and_preserves_source(self):
        result, requests = self._refresh_primary(
            {
                "/careers": httpx.Response(
                    301, headers={"location": WORKDAY_REDIRECT}
                )
            }
        )

        self.assertEqual(result["status"], "BLOCKED", result)
        monitor = self._monitor(self.store, self.primary_source["id"])
        self.assertEqual(monitor["status"], "REDISCOVERY_REQUIRED")
        self.assertEqual(monitor["last_error"], "REDIRECT_BLOCKED")
        self.assertIsNotNone(monitor["rediscovery_operation_id"])
        self.assertEqual(
            requests,
            [
                "https://monitored.example/robots.txt",
                "https://monitored.example/careers",
            ],
        )
        reviews = self._reviews(self.store)
        self.assertEqual(len(reviews), 1, reviews)
        payload = reviews[0]["payload"]
        self.assertEqual(payload["status"], "MATCH")
        self.assertEqual(payload["provider"], "workday")
        self.assertIn("REDIRECT_HOSTNAME", payload["evidence"])
        self.assertFalse(payload["application_supported"])
        self.assertEqual(payload["visible_careers_url"], "https://monitored.example/careers")
        self.assertEqual(payload["company_source_id"], self.primary_source["id"])
        self.assertEqual(
            payload["redirect_detection"],
            {
                "provider": "workday",
                "tenant": "acme",
                "verified": False,
                "destination_fetched": False,
            },
        )
        serialized = json.dumps(payload)
        for excluded in ("secret_ref", "utm_source", "myworkdayjobs"):
            self.assertNotIn(excluded, serialized)
        with self.store.engine.connect() as connection:
            persisted = dict(
                connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.id == self.primary_source["id"]
                    )
                ).mappings().one()
            )
            rediscovery = dict(
                connection.execute(
                    select(m.operations).where(
                        m.operations.c.id == monitor["rediscovery_operation_id"]
                    )
                ).mappings().one()
            )
        self.assertEqual(
            {key: persisted[key] for key in self.source_snapshot},
            self.source_snapshot,
        )
        self.assertEqual(rediscovery["state"], "QUEUED")
        self.assertEqual(rediscovery["params"]["trigger_reason"], "KNOWN_SOURCE_BROKEN")
        self.assertEqual(self.store.count("canonical_jobs"), 0)

    def test_monitored_non_ats_career_redirect_records_no_ats_review(self):
        result, requests = self._refresh_primary(
            {
                "/careers": httpx.Response(
                    301, headers={"location": "https://moved.example/careers"}
                )
            }
        )

        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(
            self._monitor(self.store, self.primary_source["id"])["last_error"],
            "REDIRECT_BLOCKED",
        )
        self.assertEqual(
            requests,
            [
                "https://monitored.example/robots.txt",
                "https://monitored.example/careers",
            ],
        )
        self.assertEqual(self._reviews(self.store), [])


if __name__ == "__main__":
    unittest.main()
