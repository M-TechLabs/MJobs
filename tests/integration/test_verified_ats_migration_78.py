"""Issue #78 / MJ-REQ-077: verified Greenhouse-to-Workday migration refusal and retention.

A verified employer's same-origin career page stops advertising its enrolled
Greenhouse board and now embeds Workday.  Workday is detectable but has no
public enumeration/enrollment path, so the ordinary operation, a retry, and a
monitored ``preserve_source_id`` rediscovery must each surface a reviewable
refusal while the prior Greenhouse CompanyJobSource, collector, jobs and
history survive a store reopen and stay collectable.

No enrollment seam is patched: the refusal is produced by production
detection and enrollment code.  This proves the safe-refusal/retention half
of MJ-REQ-077 only; validating a new Workday CompanyJobSource is not
reachable through current public boundaries.
"""
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.flywheel import discover_company_source
from services.company_discovery.public_client import PublicCompanyClient, PublicFetchError
from services.company_discovery.sources import list_company_job_sources
from services.discovery.sources.collect import collect_source
from services.discovery.sources.greenhouse import Greenhouse
import tests.integration.test_ats_migration_retention as retention

_BASE = retention.ATSMigrationRetentionTests

WORKDAY_CAREERS_HTML = (
    "<html><head><title>Careers at Example Systems</title>"
    '<script src="https://acme.wd5.myworkdayjobs.com/wday/assets/embed.js"></script>'
    "</head><body><h1>Careers</h1>"
    '<iframe src="https://acme.wd5.myworkdayjobs.com/en-US/careers"></iframe>'
    "</body></html>"
)


class VerifiedGreenhouseToWorkdayMigration78Tests(unittest.TestCase):
    """Greenhouse-to-Workday transition is refused for review without losing history."""

    # Reuse the verified-owned synthetic fixture helpers without re-collecting
    # the sibling module's tests (module import, not class import).
    setUp = _BASE.setUp
    tearDown = _BASE.tearDown
    _fetch_page = _BASE._fetch_page
    _greenhouse_get = _BASE._greenhouse_get
    _lever_get = _BASE._lever_get
    _patch_fetch = _BASE._patch_fetch
    _run_discovery = _BASE._run_discovery
    _enroll_prior_greenhouse_source = _BASE._enroll_prior_greenhouse_source
    _snapshot_greenhouse_history = _BASE._snapshot_greenhouse_history
    _assert_retained_source_matches = _BASE._assert_retained_source_matches
    _assert_preserved_history = _BASE._assert_preserved_history

    def _workday_reviews(self, store):
        with store.engine.connect() as connection:
            rows = list(
                connection.execute(
                    select(m.audit).where(
                        m.audit.c.entity_id == "canonical-employer",
                        m.audit.c.action == "COMPANY_ATS_DETECTION_REVIEW",
                    )
                ).mappings()
            )
        return [row for row in rows if row["payload"].get("provider") == "workday"]

    def test_greenhouse_to_workday_migration_and_retry_refuse_for_review_and_preserve_history_after_reopen(self):
        gh_source = self._enroll_prior_greenhouse_source()
        before = self._snapshot_greenhouse_history(self.store, gh_source)
        self.assertEqual(len(before["job_ids"]), 1)
        self.assertEqual(len(before["posting_ids"]), 1)
        self.assertEqual(len(before["observation_ids"]), 1)

        # The verified same-origin career page now embeds Workday instead of
        # the enrolled Greenhouse board (no redirect, no simulated seam).
        self.pages["/careers"] = (200, {}, WORKDAY_CAREERS_HTML)

        first = self._run_discovery("KNOWN_SOURCE_BROKEN", request_id="workday-migration-78")
        self.assertEqual(first["status"], "BLOCKED", first)
        self.assertEqual(first["error_category"], "COMPANY_ATS_ENUMERATION_UNSUPPORTED", first)

        # An operator retry of the same transition is refused identically and
        # does not accumulate partial Workday configuration.
        retried = self._run_discovery("KNOWN_SOURCE_BROKEN", request_id="workday-migration-78-retry")
        self.assertEqual(retried["status"], "BLOCKED", retried)
        self.assertEqual(retried["error_category"], "COMPANY_ATS_ENUMERATION_UNSUPPORTED", retried)

        # Monitored rediscovery bound to the prior Greenhouse source also refuses.
        with self._patch_fetch():
            client = PublicCompanyClient(self.candidate["company_website"])
            try:
                with self.assertRaisesRegex(PublicFetchError, "COMPANY_ATS_ENUMERATION_UNSUPPORTED"):
                    discover_company_source(
                        self.store,
                        self.candidate,
                        client,
                        profile_id="fixture",
                        preserve_source_id=gh_source["id"],
                    )
            finally:
                client.close()

        # The retained Greenhouse collector remains operational after the refusals.
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.job_sources)
                .where(m.job_sources.c.id == gh_source["collector_source_id"])
                .values(last_attempt="2000-01-01T00:00:00+00:00", backoff_until=None)
            )
        with patch.object(
            Greenhouse,
            "_get",
            lambda adapter, suffix, params=None: self._greenhouse_get(adapter, suffix, params),
        ):
            collect_source(self.store, gh_source["collector_source_id"], "fixture")

        self.store.engine.dispose()
        reopened = Store(self.url)
        try:
            sources = list_company_job_sources(reopened, "canonical-employer")
            self.assertEqual(len(sources), 1)
            self._assert_retained_source_matches(sources[0], gh_source, allow_newer_timestamps=True)
            self._assert_preserved_history(reopened, gh_source, before, expected_observations=2)

            with reopened.engine.connect() as connection:
                tenants = list(
                    connection.execute(
                        select(m.company_ats_tenants).where(
                            m.company_ats_tenants.c.company_id == "canonical-employer"
                        )
                    ).mappings()
                )
                collectors = list(connection.execute(select(m.job_sources)).mappings())
                discovered = list(
                    connection.execute(
                        select(m.audit).where(
                            m.audit.c.entity_id == "canonical-employer",
                            m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                        )
                    ).mappings()
                )
            self.assertEqual([row["provider"] for row in tenants], ["greenhouse"])
            self.assertEqual([row["provider"] for row in collectors], ["greenhouse"])
            self.assertEqual(
                [row["payload"]["company_source_id"] for row in discovered], [gh_source["id"]]
            )

            # Each refused attempt leaves a reviewable Workday detection record
            # that does not claim application support.
            reviews = self._workday_reviews(reopened)
            self.assertGreaterEqual(len(reviews), 3)
            for review in reviews:
                payload = review["payload"]
                self.assertEqual(payload["status"], "MATCH")
                self.assertEqual(
                    payload["visible_careers_url"], "https://employer.example/careers", payload
                )
                candidates = payload["candidates"]
                self.assertTrue(candidates, payload)
                self.assertEqual(
                    {candidate["provider"] for candidate in candidates}, {"workday"}, payload
                )
                self.assertFalse(payload["application_supported"])
                self.assertTrue(
                    {"SCRIPT_URL", "NETWORK_ENDPOINT"}.issubset(set(payload["evidence"])), payload
                )

            with (
                patch.dict(os.environ, self.env),
                TestClient(
                    create_app(
                        reopened,
                        "http://127.0.0.1:18799",
                        self.root / "outputs",
                        redis_url="redis://127.0.0.1:1/0",
                        operation_mode="PERSONAL",
                    )
                ) as api,
            ):
                registry = api.get("/company-sources", params={"company_id": "canonical-employer"})
                self.assertEqual(registry.status_code, 200, registry.text)
                listed = registry.json()["company_sources"]
                self.assertEqual([row["id"] for row in listed], [gh_source["id"]])
                self.assertEqual(listed[0]["provider"], "greenhouse")
                view = api.get("/company-sources/view", params={"profile_id": "fixture"})
                self.assertEqual(view.status_code, 200, view.text)
                view_by_id = {row["id"]: row for row in view.json()["company_sources"]}
                self.assertEqual(set(view_by_id), {gh_source["id"]})
                self.assertEqual(view_by_id[gh_source["id"]]["jobs_found"], 1)
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
