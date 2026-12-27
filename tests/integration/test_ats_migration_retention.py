"""ATS source retention, refusal, and secondary-enrollment checks for MJ-REQ-077."""
from copy import deepcopy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.ats_detection.detector import detect_ats
from services.company_discovery.domains import record_company_domain
from services.company_discovery.flywheel import discover_company_source
from services.company_discovery.public_client import PublicCompanyClient, PublicFetchError
from services.company_discovery.sources import list_company_job_sources
from services.company_discovery.triggers import queue_company_discovery
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import collect_source
from services.discovery.sources.errors import SourceError
from services.discovery.sources.greenhouse import Greenhouse
from services.discovery.sources.lever import Lever
from workers.tasks import execute_operation


SYNTHETIC_PROFILE = {
    "id": "fixture",
    "name": "Alex Fixture",
    "email": "alex@example.test",
    "answers": [
        {
            "id": key,
            "text": value,
            "source": "fictional-test-profile",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        }
        for key, value in (
            ("country", "United States"),
            ("remote", "yes"),
            ("fixture_question", "Controlled fictional test application."),
        )
    ],
    "facts": [
        {
            "id": "python",
            "text": "Python",
            "kind": "skill",
            "source": "fictional-test-profile",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        },
        {
            "id": "sql",
            "text": "SQL",
            "kind": "skill",
            "source": "fictional-test-profile",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        },
    ],
}

_SOURCE_IDENTITY_FIELDS = (
    "id",
    "company_id",
    "provider",
    "tenant",
    "endpoint",
    "career_url",
    "collection_strategy",
    "enabled",
    "priority",
    "origin",
    "discovered_automatically",
    "ats_tenant_id",
    "collector_source_id",
)


class ATSMigrationRetentionTests(unittest.TestCase):
    """Verify prior Greenhouse identity/history retention across outages, refusals, and secondary enrollment."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'ats_migration.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(deepcopy(SYNTHETIC_PROFILE))
        with self.store.engine.begin() as connection:
            upsert(
                connection,
                m.companies,
                {"id": "canonical-employer", "name": "Example Systems", "domain": ""},
            )
        record_company_domain(
            self.store,
            "canonical-employer",
            "employer.example",
            "FIRST_PARTY_JOB_LINK",
            ["synthetic verified employer posting"],
        )
        save_search_profile(
            self.store,
            {
                "id": "all-sources",
                "profile_id": "fixture",
                "name": "All employers",
                "enabled": True,
                "source_ids": [],
            },
        )
        self.env = {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_OUTPUT_DIR": str(self.root / "outputs"),
        }
        self.candidate = {
            "company_name": "Example Systems",
            "company_website": "https://employer.example/",
        }
        self.pages = {
            "/robots.txt": (200, {}, "User-agent: *\nAllow: /"),
            "/": (200, {}, '<a rel="careers" href="/careers">Careers</a>'),
            "/careers": (
                200,
                {},
                '<script src="https://boards.greenhouse.io/embed/job_board/js?for=example"></script>',
            ),
        }
        self.greenhouse_jobs = [
            {
                "id": 101,
                "title": "Platform Engineer",
                "content": "<p>Distributed Go infrastructure role</p>",
                "location": {"name": "Remote"},
                "absolute_url": "https://job-boards.greenhouse.io/example/jobs/101",
            }
        ]
        self.lever_jobs = [
            {
                "id": "00000000-0000-0000-0000-000000000201",
                "text": "Senior Infrastructure Engineer",
                "description": "<p>Distributed Go infrastructure role. Full-time.</p>",
                "categories": {"location": "Remote, United States", "commitment": "Full-time"},
                "workplaceType": "remote",
                "hostedUrl": "https://jobs.lever.co/example/00000000-0000-0000-0000-000000000201",
                "applyUrl": "https://jobs.lever.co/example/00000000-0000-0000-0000-000000000201/apply",
            }
        ]

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _fetch_page(self, _client, url, _deadline):
        request = httpx.Request("GET", url)
        entry = self.pages.get(request.url.path)
        if entry is None:
            return httpx.Response(404, request=request)
        status, headers, body = entry
        return httpx.Response(status, headers=headers, text=body, request=request)

    def _greenhouse_get(self, _adapter, suffix, _params=None):
        return {"name": "Example Systems"} if not suffix else {"jobs": self.greenhouse_jobs}

    def _lever_get(self, _adapter, _suffix, _params=None):
        return list(self.lever_jobs)

    def _patch_fetch(self):
        return patch.object(
            PublicCompanyClient,
            "_request_once",
            lambda client, url, deadline: self._fetch_page(client, url, deadline),
        )

    def _run_discovery(self, reason="USER_ADDED_COMPANY", request_id=None):
        queued = queue_company_discovery(
            self.store,
            self.candidate,
            reason,
            profile_id="fixture",
            public=True,
            request_id=request_id,
        )
        self.assertEqual(queued["status"], "QUEUED", queued)
        with (
            patch.dict(os.environ, self.env),
            self._patch_fetch(),
            patch.object(
                Greenhouse,
                "_get",
                lambda adapter, suffix, params=None: self._greenhouse_get(adapter, suffix, params),
            ),
            patch.object(
                Lever,
                "_get",
                lambda adapter, suffix, params=None: self._lever_get(adapter, suffix, params),
            ),
        ):
            return execute_operation(queued["operation_id"])

    def _enroll_prior_greenhouse_source(self):
        result = self._run_discovery("USER_ADDED_COMPANY")
        self.assertEqual(result["status"], "COMPLETED", result)
        sources = list_company_job_sources(self.store, "canonical-employer")
        self.assertEqual(len(sources), 1)
        source = sources[0]
        self.assertEqual(source["provider"], "greenhouse")
        self.assertEqual(source["tenant"], "example")
        self.assertTrue(source["enabled"])
        self.assertIsNotNone(source["last_success"])
        return source

    def _snapshot_greenhouse_history(self, store, gh_source):
        with store.engine.connect() as connection:
            jobs = list(
                connection.execute(
                    select(m.jobs).where(m.jobs.c.company_id == "canonical-employer")
                ).mappings()
            )
            postings = list(
                connection.execute(
                    select(m.postings).where(m.postings.c.source == gh_source["endpoint"])
                ).mappings()
            )
            posting_ids = {row["id"] for row in postings}
            snapshots = (
                list(
                    connection.execute(
                        select(m.posting_snapshots).where(
                            m.posting_snapshots.c.posting_id.in_(posting_ids)
                        )
                    ).mappings()
                )
                if posting_ids
                else []
            )
            routes = list(
                connection.execute(
                    select(m.routes).where(m.routes.c.provider == "greenhouse")
                ).mappings()
            )
            observations = list(
                connection.execute(
                    select(m.source_quality_observations).where(
                        m.source_quality_observations.c.configured_source_id
                        == gh_source["collector_source_id"]
                    )
                ).mappings()
            )
            collector = dict(
                connection.execute(
                    select(m.job_sources).where(
                        m.job_sources.c.id == gh_source["collector_source_id"]
                    )
                )
                .mappings()
                .one()
            )
            audits = list(
                connection.execute(
                    select(m.audit).order_by(m.audit.c.timestamp, m.audit.c.id)
                ).mappings()
            )
        return {
            "job_ids": {row["id"] for row in jobs},
            "posting_ids": posting_ids,
            "snapshot_ids": {row["id"] for row in snapshots},
            "route_ids": {row["id"] for row in routes},
            "observation_ids": {row["id"] for row in observations},
            "collector": collector,
            "audit_ids": {row["id"] for row in audits},
        }

    def _assert_retained_source_matches(self, actual, expected, *, allow_newer_timestamps=False):
        for key in _SOURCE_IDENTITY_FIELDS:
            self.assertEqual(actual[key], expected[key])
        if allow_newer_timestamps:
            self.assertGreaterEqual(actual["last_success"], expected["last_success"])
            self.assertGreaterEqual(actual["last_validation"], expected["last_validation"])
        else:
            self.assertEqual(actual, expected)

    def _assert_preserved_history(
        self,
        store,
        gh_source,
        before,
        *,
        expected_observations=None,
        exact_jobs=True,
    ):
        after = self._snapshot_greenhouse_history(store, gh_source)
        if exact_jobs:
            self.assertEqual(after["job_ids"], before["job_ids"])
        else:
            self.assertTrue(before["job_ids"].issubset(after["job_ids"]))
        self.assertEqual(after["posting_ids"], before["posting_ids"])
        self.assertEqual(after["snapshot_ids"], before["snapshot_ids"])
        self.assertEqual(after["route_ids"], before["route_ids"])
        if expected_observations is None:
            self.assertEqual(after["observation_ids"], before["observation_ids"])
        else:
            self.assertTrue(before["observation_ids"].issubset(after["observation_ids"]))
            self.assertEqual(len(after["observation_ids"]), expected_observations)
        self.assertTrue(before["audit_ids"].issubset(after["audit_ids"]))
        self.assertEqual(after["collector"]["id"], before["collector"]["id"])
        self.assertEqual(after["collector"]["health_status"], "HEALTHY")
        self.assertTrue(after["collector"]["enabled"])
        return after

    def test_ordinary_outage_and_unavailable_or_ambiguous_data_preserve_prior_greenhouse_source_after_reopen(self):
        gh_source = self._enroll_prior_greenhouse_source()
        before = self._snapshot_greenhouse_history(self.store, gh_source)
        self.assertEqual(len(before["job_ids"]), 1)
        self.assertEqual(len(before["posting_ids"]), 1)
        self.assertEqual(len(before["observation_ids"]), 1)

        # Temporary/ordinary provider outage records failure telemetry without
        # replacing or disabling the active Greenhouse CompanyJobSource or its history.
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.job_sources)
                .where(m.job_sources.c.id == gh_source["collector_source_id"])
                .values(last_attempt="2000-01-01T00:00:00+00:00", backoff_until=None)
            )
        with patch.object(Greenhouse, "_get", side_effect=SourceError("SOURCE_HTTP_503")):
            with self.assertRaisesRegex(SourceError, "SOURCE_HTTP_503"):
                collect_source(self.store, gh_source["collector_source_id"], "fixture")

        after_outage = self._snapshot_greenhouse_history(self.store, gh_source)
        self.assertEqual(after_outage["collector"]["health_status"], "FAILED")
        self.assertEqual(after_outage["collector"]["consecutive_failures"], 1)
        self.assertEqual(after_outage["collector"]["last_error"], "SOURCE_HTTP_503")
        self.assertIsNotNone(after_outage["collector"]["backoff_until"])
        self.assertEqual(len(after_outage["observation_ids"]), 2)
        self.assertEqual(after_outage["posting_ids"], before["posting_ids"])

        # Once the temporary outage clears, the original Greenhouse collector recovers in place.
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

        # Unavailable career page data (HTTP 503 / uncorroborated content) refuses
        # replacement without altering the active Greenhouse config.
        self.pages["/careers"] = (503, {}, "Service temporarily unavailable")
        unavailable_http = self._run_discovery(
            "KNOWN_SOURCE_BROKEN", request_id="unavailable-careers-http-check"
        )
        self.assertEqual(unavailable_http["status"], "QUEUED", unavailable_http)
        self.assertEqual(unavailable_http["error_category"], "HTTP_STATUS_ERROR", unavailable_http)

        self.pages["/careers"] = (200, {}, "<html><body>No openings listed</body></html>")
        unavailable_content = self._run_discovery(
            "KNOWN_SOURCE_BROKEN", request_id="unavailable-careers-content-check"
        )
        self.assertEqual(unavailable_content["status"], "BLOCKED", unavailable_content)
        self.assertEqual(
            unavailable_content["error_category"], "COMPANY_ATS_REVIEW_REQUIRED", unavailable_content
        )

        # Ambiguous ATS signals (equal-strength Greenhouse and Workday evidence) refuse
        # replacement and leave the prior Greenhouse source active and intact.
        self.pages["/careers"] = (
            200,
            {},
            '<div data-ats-provider="greenhouse"></div><div data-ats-provider="workday"></div>',
        )
        ambiguous = self._run_discovery("KNOWN_SOURCE_BROKEN", request_id="ambiguous-signal-check")
        self.assertEqual(ambiguous["status"], "BLOCKED", ambiguous)
        self.assertEqual(ambiguous["error_category"], "COMPANY_ATS_REVIEW_REQUIRED", ambiguous)

        with self._patch_fetch():
            client = PublicCompanyClient(self.candidate["company_website"])
            try:
                with self.assertRaisesRegex(PublicFetchError, "COMPANY_ATS_REVIEW_REQUIRED"):
                    discover_company_source(
                        self.store,
                        self.candidate,
                        client,
                        profile_id="fixture",
                        preserve_source_id=gh_source["id"],
                    )
            finally:
                client.close()

        self.store.engine.dispose()
        reopened = Store(self.url)
        try:
            sources = list_company_job_sources(reopened, "canonical-employer")
            self.assertEqual(len(sources), 1)
            self._assert_retained_source_matches(
                sources[0], gh_source, allow_newer_timestamps=True
            )
            self._assert_preserved_history(
                reopened, gh_source, before, expected_observations=3
            )
            with reopened.engine.connect() as connection:
                reviews = list(
                    connection.execute(
                        select(m.audit).where(
                            m.audit.c.action == "COMPANY_ATS_DETECTION_REVIEW",
                            m.audit.c.entity_id == "canonical-employer",
                        )
                    ).mappings()
                )
            self.assertTrue(any(row["payload"].get("status") == "NO_MATCH" for row in reviews))
            self.assertTrue(any(row["payload"].get("status") == "AMBIGUOUS" for row in reviews))
        finally:
            reopened.engine.dispose()

    def test_monitored_replacement_with_preserve_source_id_is_rejected_and_retains_prior_source_after_reopen(self):
        gh_source = self._enroll_prior_greenhouse_source()
        before = self._snapshot_greenhouse_history(self.store, gh_source)

        # Career page now points to another supported provider (Lever), but monitored
        # replacement bound via preserve_source_id must refuse silent replacement.
        self.pages["/careers"] = (
            200,
            {},
            '<a href="https://jobs.lever.co/example">Open jobs</a>',
        )
        with self._patch_fetch():
            client = PublicCompanyClient(self.candidate["company_website"])
            try:
                with (
                    patch.object(
                        Lever,
                        "_get",
                        lambda adapter, suffix, params=None: self._lever_get(
                            adapter, suffix, params
                        ),
                    ),
                    self.assertRaisesRegex(
                        PublicFetchError, "COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED"
                    ),
                ):
                    discover_company_source(
                        self.store,
                        self.candidate,
                        client,
                        profile_id="fixture",
                        preserve_source_id=gh_source["id"],
                    )
            finally:
                client.close()

        self.store.engine.dispose()
        reopened = Store(self.url)
        try:
            sources = list_company_job_sources(reopened, "canonical-employer")
            self.assertEqual(len(sources), 1)
            self._assert_retained_source_matches(sources[0], gh_source)
            self._assert_preserved_history(reopened, gh_source, before)
            with reopened.engine.connect() as connection:
                self.assertEqual(
                    len(
                        list(
                            connection.execute(
                                select(m.company_ats_tenants).where(
                                    m.company_ats_tenants.c.company_id == "canonical-employer"
                                )
                            ).mappings()
                        )
                    ),
                    1,
                )
                self.assertEqual(len(list(connection.execute(select(m.job_sources)).mappings())), 1)
        finally:
            reopened.engine.dispose()

    def test_unbound_secondary_lever_enrollment_adds_second_source_without_replacing_prior_greenhouse_history(self):
        gh_source = self._enroll_prior_greenhouse_source()
        before = self._snapshot_greenhouse_history(self.store, gh_source)

        # Unbound discovery without preserve_source_id enrolls Lever as a second active
        # source; this is secondary enrollment rather than provider-replacing migration.
        self.pages["/careers"] = (
            200,
            {},
            '<a href="https://jobs.lever.co/example">Open jobs</a>',
        )
        secondary = self._run_discovery("KNOWN_SOURCE_BROKEN", request_id="secondary-lever-enrollment")
        self.assertEqual(secondary["status"], "COMPLETED", secondary)

        self.store.engine.dispose()
        reopened = Store(self.url)
        try:
            sources = list_company_job_sources(reopened, "canonical-employer")
            self.assertEqual({row["provider"] for row in sources}, {"greenhouse", "lever"})
            retained_gh = next(row for row in sources if row["provider"] == "greenhouse")
            enrolled_lever = next(row for row in sources if row["provider"] == "lever")

            self._assert_retained_source_matches(retained_gh, gh_source)
            self.assertNotEqual(enrolled_lever["id"], retained_gh["id"])
            self.assertEqual(enrolled_lever["company_id"], "canonical-employer")
            self.assertEqual(enrolled_lever["tenant"], "global:example")
            self.assertEqual(enrolled_lever["collection_strategy"], "API")
            self.assertEqual(enrolled_lever["confidence"], 0.99)
            self.assertTrue(enrolled_lever["enabled"])
            self.assertIsNotNone(enrolled_lever["last_success"])

            self._assert_preserved_history(reopened, retained_gh, before, exact_jobs=False)

            with reopened.engine.connect() as connection:
                tenants = list(
                    connection.execute(
                        select(m.company_ats_tenants).where(
                            m.company_ats_tenants.c.company_id == "canonical-employer"
                        )
                    ).mappings()
                )
                collectors = list(connection.execute(select(m.job_sources)).mappings())
                jobs = list(
                    connection.execute(
                        select(m.jobs).where(m.jobs.c.company_id == "canonical-employer")
                    ).mappings()
                )
                routes = list(
                    connection.execute(
                        select(m.routes).where(m.routes.c.company_id == "canonical-employer")
                    ).mappings()
                )
                observations = list(
                    connection.execute(select(m.source_quality_observations)).mappings()
                )
                discovered_audits = list(
                    connection.execute(
                        select(m.audit).where(
                            m.audit.c.entity_id == "canonical-employer",
                            m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                        )
                    ).mappings()
                )

            self.assertEqual({row["provider"] for row in tenants}, {"greenhouse", "lever"})
            self.assertEqual({row["provider"] for row in collectors}, {"greenhouse", "lever"})
            self.assertEqual(len(jobs), 2)
            self.assertEqual({row["provider"] for row in routes}, {"greenhouse", "lever"})
            self.assertEqual(len(observations), 2)
            self.assertEqual(
                {row["payload"]["company_source_id"] for row in discovered_audits},
                {retained_gh["id"], enrolled_lever["id"]},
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
                ) as client,
            ):
                registry = client.get("/company-sources", params={"company_id": "canonical-employer"})
                self.assertEqual(registry.status_code, 200, registry.text)
                self.assertEqual(
                    {row["id"] for row in registry.json()["company_sources"]},
                    {retained_gh["id"], enrolled_lever["id"]},
                )
                view_response = client.get("/company-sources/view", params={"profile_id": "fixture"})
                self.assertEqual(view_response.status_code, 200, view_response.text)
                view_by_id = {
                    row["id"]: row for row in view_response.json()["company_sources"]
                }
                self.assertEqual(view_by_id[retained_gh["id"]]["provider"], "greenhouse")
                self.assertEqual(view_by_id[retained_gh["id"]]["jobs_found"], 1)
                self.assertEqual(view_by_id[enrolled_lever["id"]]["provider"], "lever")
                self.assertEqual(view_by_id[enrolled_lever["id"]]["jobs_found"], 1)
        finally:
            reopened.engine.dispose()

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

    def test_cross_origin_redirect_denial_and_simulated_unavailable_enumeration_preserve_prior_source_after_reopen(self):
        gh_source = self._enroll_prior_greenhouse_source()
        before = self._snapshot_greenhouse_history(self.store, gh_source)

        # Detector recognizes Workday from redirected career URL evidence in isolation.
        detected = detect_ats(
            "https://acme.wd5.myworkdayjobs.com/careers",
            '<div data-ats-provider="workday"></div>',
            redirect_chain=[
                "https://employer.example/careers",
                "https://acme.wd5.myworkdayjobs.com/careers",
            ],
        )
        self.assertEqual(detected.status, "MATCH")
        self.assertEqual(detected.provider, "workday")

        # Real cross-origin redirect denial in PublicCompanyClient/bounded_get blocks
        # off-origin career redirects while leaving the prior Greenhouse source intact.
        self.pages["/careers"] = (
            302,
            {"location": "https://acme.wd5.myworkdayjobs.com/careers"},
            "",
        )
        redirect_result = self._run_discovery("KNOWN_SOURCE_BROKEN", request_id="redirect-denial-check")
        self.assertEqual(redirect_result["status"], "BLOCKED", redirect_result)
        self.assertEqual(redirect_result["error_category"], "REDIRECT_BLOCKED", redirect_result)

        # Simulate unavailable enumeration at the supported ats_enrollment seam without
        # assuming any particular external ATS provider remains permanently unsupported.
        self.pages["/careers"] = (
            200,
            {},
            '<a href="https://jobs.lever.co/example">Open jobs</a>',
        )
        with patch(
            "services.company_discovery.ats_enrollment.enroll_public_ats",
            side_effect=PublicFetchError("COMPANY_ATS_ENUMERATION_UNSUPPORTED"),
        ):
            unavailable_enum = self._run_discovery(
                "KNOWN_SOURCE_BROKEN",
                request_id="simulated-unavailable-enumeration",
            )
        self.assertEqual(unavailable_enum["status"], "BLOCKED", unavailable_enum)
        self.assertEqual(
            unavailable_enum["error_category"],
            "COMPANY_ATS_ENUMERATION_UNSUPPORTED",
            unavailable_enum,
        )

        self.store.engine.dispose()
        reopened = Store(self.url)
        try:
            sources = list_company_job_sources(reopened, "canonical-employer")
            self.assertEqual(len(sources), 1)
            self._assert_retained_source_matches(sources[0], gh_source)
            self._assert_preserved_history(reopened, gh_source, before)
            with reopened.engine.connect() as connection:
                reviews = list(
                    connection.execute(
                        select(m.audit).where(
                            m.audit.c.entity_id == "canonical-employer",
                            m.audit.c.action == "COMPANY_ATS_DETECTION_REVIEW",
                        )
                    ).mappings()
                )
            self.assertTrue(
                any(
                    row["payload"].get("status") == "MATCH"
                    and row["payload"].get("provider") == "lever"
                    for row in reviews
                )
            )
        finally:
            reopened.engine.dispose()

    def test_greenhouse_to_workday_redirect_repro_pins_missing_transitions_and_retains_history(self):
        gh_source = self._enroll_prior_greenhouse_source()
        before = self._snapshot_greenhouse_history(self.store, gh_source)

        # Detector alone recognizes Workday on a redirected myworkdayjobs.com career URL.
        detected = detect_ats(
            "https://acme.wd5.myworkdayjobs.com/careers",
            '<div data-ats-provider="workday"></div>',
            redirect_chain=[
                "https://employer.example/careers",
                "https://acme.wd5.myworkdayjobs.com/careers",
            ],
        )
        self.assertEqual(detected.status, "MATCH")
        self.assertEqual(detected.provider, "workday")

        # Missing transition 1: PublicCompanyClient/bounded_get reject cross-origin redirects.
        self.pages["/careers"] = (
            302,
            {"location": "https://acme.wd5.myworkdayjobs.com/careers"},
            "",
        )
        redirect_result = self._run_discovery("KNOWN_SOURCE_BROKEN", request_id="workday-redirect-repro")
        self.assertEqual(redirect_result["status"], "BLOCKED", redirect_result)
        self.assertEqual(redirect_result["error_category"], "REDIRECT_BLOCKED", redirect_result)

        # Missing transition 2: Even on a same-origin page where Workday is detected
        # with MATCH confidence, enroll_public_ats/registry have no Workday enumerator.
        self.pages["/careers"] = (200, {}, '<div data-ats-provider="workday"></div>')
        workday_result = self._run_discovery("KNOWN_SOURCE_BROKEN", request_id="workday-same-origin-repro")
        self.assertEqual(workday_result["status"], "BLOCKED", workday_result)
        self.assertEqual(
            workday_result["error_category"],
            "COMPANY_ATS_ENUMERATION_UNSUPPORTED",
            workday_result,
        )

        self.store.engine.dispose()
        reopened = Store(self.url)
        try:
            sources = list_company_job_sources(reopened, "canonical-employer")
            self.assertEqual(sources, [gh_source])
            after = self._snapshot_greenhouse_history(reopened, gh_source)
            self.assertEqual(after["job_ids"], before["job_ids"])
            self.assertEqual(after["posting_ids"], before["posting_ids"])
            self.assertEqual(after["snapshot_ids"], before["snapshot_ids"])
            self.assertEqual(after["route_ids"], before["route_ids"])
            self.assertEqual(after["observation_ids"], before["observation_ids"])
            self.assertTrue(before["audit_ids"].issubset(after["audit_ids"]))
            with reopened.engine.connect() as connection:
                reviews = list(
                    connection.execute(
                        select(m.audit).where(
                            m.audit.c.entity_id == "canonical-employer",
                            m.audit.c.action == "COMPANY_ATS_DETECTION_REVIEW",
                        )
                    ).mappings()
                )
            self.assertTrue(
                any(
                    row["payload"].get("status") == "MATCH"
                    and row["payload"].get("provider") == "workday"
                    for row in reviews
                )
            )
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
