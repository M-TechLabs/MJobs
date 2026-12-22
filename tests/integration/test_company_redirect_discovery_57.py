"""Integration tests for profile/job/route-scoped blocked-ATS discovery (#57)."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.requests import record_discovery_request
from services.dedupe.route_redirects import RouteRedirectProbeClient
from tests.integration.test_spine import PROFILE


class CompanyRedirectDiscovery57Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-redirect-discovery-57-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'discovery57.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.profile = copy.deepcopy(PROFILE)
        self.profile["preferences"] = {
            "company_discovery": {
                "company_discovery_enabled": True,
                "minimum_match_for_discovery": 60,
                "priority_match_for_discovery": 80,
                "max_new_company_discoveries_per_hour": 12,
            }
        }
        self.store.save_profile(self.profile)
        self.profile = self.store.profile(self.profile["id"])
        self.foreign_profile = copy.deepcopy(PROFILE)
        self.foreign_profile["id"] = "foreign-profile-57"
        self.store.save_profile(self.foreign_profile)
        self.foreign_profile = self.store.profile(self.foreign_profile["id"])

        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "comp-57",
                "name": "Acme Discovery Co",
                "domain": "acme57.example",
            })
            upsert(connection, m.company_sources, {
                "id": "src-57",
                "company_id": "comp-57",
                "provider": "job-board",
                "tenant": "",
                "endpoint": "https://board.example/feed",
                "discovered_automatically": False,
                "origin": "AGGREGATOR_IMPORT",
                "enabled": True,
                "last_success": "2026-12-13T00:00:00Z",
            })
            upsert(connection, m.jobs, {
                "id": "job-57",
                "company_id": "comp-57",
                "requisition": "req-57",
                "title": "Platform Engineer",
                "description": "Build reliable platforms.",
                "skills": ["python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {
                    "source_resolution": {
                        "selected_candidate_id": "cand-57",
                        "authority": "AGGREGATOR",
                    }
                },
            })
            upsert(connection, m.matches, {
                "id": "match-57",
                "job_id": "job-57",
                "profile_id": self.profile["id"],
                "profile_version": self.profile["version"],
                "score": 88.0,
                "missing": [],
                "components": {},
            })
            upsert(connection, m.postings, {
                "id": "post-57",
                "job_id": "job-57",
                "source": "job-board",
                "source_job_id": "jb-57",
                "source_url": "https://board.example/jobs/57",
                "application_url": "https://board.example/redirect/57",
                "raw": {},
                "fetched_at": "2026-12-13T00:00:00Z",
            })
            upsert(connection, m.posting_snapshots, {
                "id": "snap-57",
                "posting_id": "post-57",
                "raw": {},
                "sha256": "0" * 64,
                "retrieved_at": "2026-12-13T00:00:00Z",
            })
            upsert(connection, m.source_quality_observations, {
                "id": "qual-57",
                "company_source_id": "src-57",
                "source_endpoint": "https://board.example/feed",
                "observed_at": "2026-12-13T00:00:00Z",
                "succeeded": True,
            })
            upsert(connection, m.posting_value_candidates, {
                "id": "cand-57",
                "posting_id": "post-57",
                "posting_snapshot_id": "snap-57",
                "company_source_id": "src-57",
                "quality_observation_id": "qual-57",
                "observed_at": "2026-12-13T00:00:00Z",
                "first_party_observed": False,
                "normalized": {},
                "application_url": "https://board.example/redirect/57",
            })
            upsert(connection, m.routes, {
                "id": "route-57",
                "job_id": "job-57",
                "company_id": "comp-57",
                "provider": "job-board",
                "tenant": "",
                "requisition": "req-57",
                "url": "https://board.example/redirect/57",
            })

        self.app = create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        )
        self.client = TestClient(self.app)
        self.endpoint = (
            f"/profiles/{self.profile['id']}/jobs/job-57/routes/route-57/discover-blocked-ats"
        )

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _counts(self):
        with self.store.engine.connect() as connection:
            return {
                "requests": connection.execute(
                    select(func.count()).select_from(m.company_discovery_requests)
                ).scalar_one(),
                "operations": connection.execute(
                    select(func.count()).select_from(m.operations)
                ).scalar_one(),
                "tenants": connection.execute(
                    select(func.count()).select_from(m.company_ats_tenants)
                ).scalar_one(),
                "routes": connection.execute(
                    select(func.count()).select_from(m.routes)
                ).scalar_one(),
            }

    def test_strict_body_and_preflight_rejections_do_not_call_resolver_or_write(self):
        with patch("apps.api.company_route_discovery.resolve_aggregator_redirect") as mocked:
            # Extra untrusted fields rejected at schema boundary.
            for bad_body in (
                {"expected_profile_version": self.profile["version"], "tenant": "evil"},
                {"expected_profile_version": self.profile["version"], "url": "https://evil.example"},
                {"expected_profile_version": self.profile["version"], "claims": ["ADMIN"]},
            ):
                resp = self.client.post(self.endpoint, json=bad_body)
                self.assertEqual(resp.status_code, 422, bad_body)

            # Stale profile version.
            resp = self.client.post(self.endpoint, json={"expected_profile_version": "f" * 64})
            self.assertEqual(resp.status_code, 409)

            # Foreign / missing match for foreign profile.
            foreign_ep = f"/profiles/{self.foreign_profile['id']}/jobs/job-57/routes/route-57/discover-blocked-ats"
            resp = self.client.post(foreign_ep, json={"expected_profile_version": self.foreign_profile["version"]})
            self.assertEqual(resp.status_code, 404)

            mocked.assert_not_called()

        # Disabled source rejected without calling resolver.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(m.company_sources.c.id == "src-57").values(enabled=False))
        with patch("apps.api.company_route_discovery.resolve_aggregator_redirect") as mocked:
            resp = self.client.post(self.endpoint, json={"expected_profile_version": self.profile["version"]})
            self.assertEqual(resp.status_code, 409)
            mocked.assert_not_called()
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(m.company_sources.c.id == "src-57").values(enabled=True))

        # Disabled company discovery policy rejected without calling resolver.
        disabled_profile = copy.deepcopy(self.profile)
        disabled_profile["preferences"]["company_discovery"]["company_discovery_enabled"] = False
        self.store.save_profile(disabled_profile)
        disabled_profile = self.store.profile(disabled_profile["id"])
        with patch("apps.api.company_route_discovery.resolve_aggregator_redirect") as mocked:
            resp = self.client.post(self.endpoint, json={"expected_profile_version": disabled_profile["version"]})
            self.assertEqual(resp.status_code, 409)
            mocked.assert_not_called()

        self.assertEqual(self._counts(), {"requests": 0, "operations": 0, "tenants": 0, "routes": 1})

    def test_blocked_greenhouse_redirect_records_needs_origin_review_idempotently_with_no_side_effects(self):
        target = "https://boards.greenhouse.io/newco/jobs/42?gh_src=secret_ref&utm_source=agg"

        def request_once(client, url, deadline):
            return httpx.Response(
                302,
                headers={"location": target},
                content=b"secret-body-payload",
                request=httpx.Request("GET", url),
            )

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            first = self.client.post(self.endpoint, json={"expected_profile_version": self.profile["version"]})
            second = self.client.post(self.endpoint, json={"expected_profile_version": self.profile["version"]})

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        body = first.json()
        self.assertEqual(body["status"], "BLOCKED")
        self.assertEqual(body["reason"], "REDIRECT_BLOCKED")
        self.assertEqual(body["ats_hint"], {
            "provider": "greenhouse",
            "tenant": "newco",
            "verified": False,
        })
        self.assertNotIn("candidate_url", body)
        self.assertNotIn("host", body["ats_hint"])
        self.assertNotIn("candidate_url", body["ats_hint"])
        self.assertEqual(body["discovery_request"]["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertEqual(body["discovery_request"]["status"], "NEEDS_ORIGIN_REVIEW")
        self.assertEqual(body["discovery_request"]["revision"], 1)
        self.assertEqual(sorted(body["discovery_request"]["reasons"]), ["HIGH_MATCH_JOB", "MATCH_ELIGIBLE_JOB", "NEW_ATS_TENANT"])
        self.assertEqual(second.json()["discovery_request"], body["discovery_request"])

        # No raw redirect URL, query, or body in response or persisted request.
        serialized = repr(body)
        self.assertNotIn("secret_ref", serialized)
        self.assertNotIn("utm_source", serialized)
        self.assertNotIn("secret-body-payload", serialized)

        self.assertEqual(self._counts(), {"requests": 1, "operations": 0, "tenants": 0, "routes": 1})
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.company_discovery_requests)).mappings().one()
            self.assertEqual(row["state"], "NEEDS_ORIGIN_REVIEW")
            self.assertIsNone(row["selected_website"])
            self.assertIsNone(row["authorization"])
            self.assertIsNone(row["operation_id"])
            self.assertEqual(row["domain_evidence"], [])

    def test_verified_tenant_control_resolves_without_creating_discovery_intent(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.company_ats_tenants, {
                "id": "tenant-57",
                "company_id": "comp-57",
                "provider": "greenhouse",
                "tenant_identifier": "newco",
                "organization_identifier": "",
                "board_identifier": "",
                "confidence": 0.95,
                "evidence": ["PUBLIC_API_BOARD"],
                "first_seen_at": "2026-12-13T00:00:00Z",
                "last_seen_at": "2026-12-13T00:00:00Z",
            })

        target = "https://boards.greenhouse.io/newco/jobs/42?gh_src=tracking"

        def request_once(client, url, deadline):
            if url == "https://board.example/redirect/57":
                return httpx.Response(302, headers={"location": target}, request=httpx.Request("GET", url))
            return httpx.Response(200, request=httpx.Request("GET", url))

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            resp = self.client.post(self.endpoint, json={"expected_profile_version": self.profile["version"]})

        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["status"], "RESOLVED_ATS_ROUTE")
        self.assertNotIn("candidate_url", data)
        self.assertNotIn("host", data)
        self.assertEqual(data["provider"], "greenhouse")
        self.assertEqual(data["tenant"], "newco")
        self.assertNotIn("ats_hint", data)
        self.assertIsNone(data["discovery_request"])
        self.assertEqual(self._counts(), {"requests": 0, "operations": 0, "tenants": 1, "routes": 1})

    def test_blocked_redirect_hints_record_review_only_request_for_qualified_providers(self):
        cases = (
            ("lever", "https://jobs.lever.co/newco/00000000-0000-0000-0000-000000000042?utm=1",
             "global:newco"),
            ("ashby", "https://jobs.ashbyhq.com/newco/job?utm=1", "newco"),
            ("workable", "https://apply.workable.com/newco/j/1", "newco"),
            ("smartrecruiters", "https://jobs.smartrecruiters.com/newco/1", "newco"),
            ("jobvite", "https://jobs.jobvite.com/newco/job/1", "newco"),
            ("workday", "https://newco.wd5.myworkdayjobs.com/en-US/External", "newco"),
        )
        for provider, target, tenant in cases:
            with self.subTest(provider=provider):
                with self.store.engine.begin() as connection:
                    connection.execute(m.company_discovery_requests.delete())

                def request_once(client, url, deadline, _target=target):
                    return httpx.Response(
                        302,
                        headers={"location": _target},
                        request=httpx.Request("GET", url),
                    )

                with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                        patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                        patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
                    first = self.client.post(
                        self.endpoint,
                        json={"expected_profile_version": self.profile["version"]},
                    )
                    second = self.client.post(
                        self.endpoint,
                        json={"expected_profile_version": self.profile["version"]},
                    )

                self.assertEqual(first.status_code, 200, first.text)
                data = first.json()
                self.assertEqual(data["status"], "BLOCKED")
                self.assertEqual(data["reason"], "REDIRECT_BLOCKED")
                self.assertEqual(data["ats_hint"], {
                    "provider": provider,
                    "tenant": tenant,
                    "verified": False,
                })
                self.assertNotIn("candidate_url", data)
                self.assertNotIn("host", data["ats_hint"])
                self.assertEqual(data["discovery_request"]["state"], "NEEDS_ORIGIN_REVIEW")
                self.assertEqual(sorted(data["discovery_request"]["reasons"]),
                                 ["HIGH_MATCH_JOB", "MATCH_ELIGIBLE_JOB", "NEW_ATS_TENANT"])
                self.assertEqual(second.json()["discovery_request"], data["discovery_request"])
                serialized = repr(data)
                self.assertNotIn("utm", serialized)
                self.assertEqual(
                    self._counts(),
                    {"requests": 1, "operations": 0, "tenants": 0, "routes": 1},
                )

        # A provider without structural tenant qualification still yields no hint.
        with self.store.engine.begin() as connection:
            connection.execute(m.company_discovery_requests.delete())

        def icims_redirect(client, url, deadline):
            return httpx.Response(
                302,
                headers={"location": "https://jobs.icims.com/newco/jobs/42"},
                request=httpx.Request("GET", url),
            )

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_request_once", icims_redirect), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            response = self.client.post(
                self.endpoint,
                json={"expected_profile_version": self.profile["version"]},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "BLOCKED")
        self.assertNotIn("ats_hint", response.json())
        self.assertIsNone(response.json()["discovery_request"])
        self.assertEqual(self._counts(), {"requests": 0, "operations": 0, "tenants": 0, "routes": 1})

    def test_existing_reviewed_or_foreign_requests_are_not_overwritten_or_downgraded(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.company_discovery_requests, {
                "id": "req-existing-57",
                "company_id": "comp-57",
                "company_source_id": "src-57",
                "candidate_id": "cand-57",
                "trigger_job_id": "job-57",
                "profile_id": self.profile["id"],
                "profile_version": self.profile["version"],
                "reasons": ["USER_SAVED_COMPANY"],
                "highest_match_score": 88.0,
                "created_at": "2026-12-13T00:00:00Z",
                "last_seen_at": "2026-12-13T00:00:00Z",
                "state": "DISMISSED",
                "revision": 3,
                "selected_website": None,
                "authorization": None,
                "domain_evidence": [],
                "source_snapshot": {
                    "company_id": "comp-57",
                    "provider": "job-board",
                    "tenant": "",
                    "endpoint": "https://board.example/feed",
                    "collector_source_id": None,
                },
                "operation_id": None,
            })
        # Note: identity('company-discovery-request', 'comp-57', 'src-57') is the deterministic id;
        # insert under that exact id so upsert hits the existing row.
        from packages.persistence.store import identity
        deterministic_id = identity("company-discovery-request", "comp-57", "src-57")
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.company_discovery_requests)
                .where(m.company_discovery_requests.c.id == "req-existing-57")
                .values(id=deterministic_id)
            )

        target = "https://boards.greenhouse.io/newco/jobs/42"

        def request_once(client, url, deadline):
            return httpx.Response(302, headers={"location": target}, request=httpx.Request("GET", url))

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            resp = self.client.post(self.endpoint, json={"expected_profile_version": self.profile["version"]})

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["discovery_request"]["state"], "DISMISSED")
        self.assertEqual(resp.json()["discovery_request"]["revision"], 3)
        self.assertEqual(resp.json()["discovery_request"]["reasons"], ["USER_SAVED_COMPANY"])

        # Foreign-owned existing request is never overwritten or returned.
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.company_discovery_requests)
                .where(m.company_discovery_requests.c.id == deterministic_id)
                .values(profile_id=self.foreign_profile["id"], state="NEEDS_ORIGIN_REVIEW", revision=1)
            )
        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            resp = self.client.post(self.endpoint, json={"expected_profile_version": self.profile["version"]})

        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.json()["discovery_request"])
        with self.store.engine.connect() as connection:
            row = connection.execute(
                select(m.company_discovery_requests).where(m.company_discovery_requests.c.id == deterministic_id)
            ).mappings().one()
            self.assertEqual(row["profile_id"], self.foreign_profile["id"])
            self.assertEqual(row["reasons"], ["USER_SAVED_COMPANY"])

    def test_snapshot_change_during_resolver_aborts_intent_write(self):
        def request_once(client, url, deadline):
            updated = copy.deepcopy(self.profile)
            updated["preferences"]["company_discovery"]["minimum_match_for_discovery"] = 70
            self.store.save_profile(updated)
            return httpx.Response(
                302,
                headers={"location": "https://boards.greenhouse.io/newco/jobs/42"},
                request=httpx.Request("GET", url),
            )

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            resp = self.client.post(self.endpoint, json={"expected_profile_version": self.profile["version"]})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self._counts(), {"requests": 0, "operations": 0, "tenants": 0, "routes": 1})

    def test_alternate_aggregator_route_under_same_job_is_rejected_without_probe_or_writes(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.routes, {
                "id": "route-alt-57",
                "job_id": "job-57",
                "company_id": "comp-57",
                "provider": "job-board",
                "tenant": "",
                "requisition": "req-57-alt",
                "url": "https://other-board.example/redirect/99",
            })
        alt_endpoint = (
            f"/profiles/{self.profile['id']}/jobs/job-57/routes/route-alt-57/discover-blocked-ats"
        )
        with patch("apps.api.company_route_discovery.resolve_aggregator_redirect") as mocked:
            resp = self.client.post(
                alt_endpoint,
                json={"expected_profile_version": self.profile["version"]},
            )
            self.assertEqual(resp.status_code, 409)
            mocked.assert_not_called()
        self.assertEqual(self._counts(), {"requests": 0, "operations": 0, "tenants": 0, "routes": 2})

    def test_post_probe_authority_snapshot_change_aborts_intent_write(self):
        def request_once(client, url, deadline):
            with self.store.engine.begin() as connection:
                upsert(connection, m.company_ats_tenants, {
                    "id": "tenant-midflight-57",
                    "company_id": "comp-57",
                    "provider": "greenhouse",
                    "tenant_identifier": "newco",
                    "organization_identifier": "",
                    "board_identifier": "",
                    "confidence": 0.95,
                    "evidence": ["PUBLIC_API_BOARD"],
                    "first_seen_at": "2026-12-13T00:00:00Z",
                    "last_seen_at": "2026-12-13T00:00:00Z",
                })
            return httpx.Response(
                302,
                headers={"location": "https://boards.greenhouse.io/newco/jobs/42"},
                request=httpx.Request("GET", url),
            )

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            resp = self.client.post(self.endpoint, json={"expected_profile_version": self.profile["version"]})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self._counts(), {"requests": 0, "operations": 0, "tenants": 1, "routes": 1})

    def test_record_discovery_request_rejects_direct_new_ats_tenant_trigger(self):
        with self.store.engine.begin() as connection:
            with self.assertRaisesRegex(ValueError, "DISCOVERY_TRIGGER_INVALID"):
                record_discovery_request(
                    connection,
                    "job-57",
                    self.profile,
                    expected_candidate_id="cand-57",
                    explicit_reason="NEW_ATS_TENANT",
                )
            with self.assertRaisesRegex(ValueError, "DISCOVERY_TRIGGER_INVALID"):
                record_discovery_request(
                    connection,
                    "job-57",
                    self.profile,
                    expected_candidate_id="cand-57",
                    _blocked_ats_hint={
                        "provider": "greenhouse",
                        "tenant": "newco",
                        "host": "boards.greenhouse.io",
                        "candidate_url": "https://boards.greenhouse.io/newco/jobs/42",
                        "verified": False,
                    },
                )


if __name__ == "__main__":
    unittest.main()
