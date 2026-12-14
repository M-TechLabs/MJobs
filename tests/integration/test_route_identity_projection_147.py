"""Red-first synthetic API control for canonical ATS route identity projection (#147)."""
import copy
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.applications.submission_admission import _route_digest
from services.dedupe.routes import canonical_ats_identity, load_job_routes, plan_application_routes, route_underlying_key
from services.documents.tailor import target_fingerprint
from services.documents.cover_letter_preview import cover_letter_preview_fingerprint_for_store
from tests.integration.test_spine import PROFILE


class RouteIdentityProjection147Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'route_identity_147.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.profile = copy.deepcopy(PROFILE)
        self.store.save_profile(self.profile)

        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "company-a", "name": "Acme Corp", "domain": "acme.test",
            })
            upsert(connection, m.company_domains, {
                "id": "dom-a", "company_id": "company-a", "domain": "acme.test",
                "verified": True, "confidence": 1.0, "verification_method": "MANUAL",
                "first_seen_at": "2026-01-01T00:00:00Z",
                "evidence": ["https://acme.test"],
            })
            upsert(connection, m.companies, {
                "id": "company-b", "name": "Beta Corp", "domain": "beta.test",
            })

            for tenant_id, company_id, provider, tenant_ident in (
                ("cat-gh-acme", "company-a", "greenhouse", "acme"),
                ("cat-gh-acme-eu", "company-a", "greenhouse", "acme-eu"),
                ("cat-lever-acme", "company-a", "lever", "global:acme"),
                ("cat-ashby-acme", "company-a", "ashby", "acme"),
                ("cat-mock-acme", "company-a", "mock-ats", "acme"),
                ("cat-gh-beta", "company-b", "greenhouse", "beta"),
            ):
                upsert(connection, m.company_ats_tenants, {
                    "id": tenant_id,
                    "company_id": company_id,
                    "provider": provider,
                    "tenant_identifier": tenant_ident,
                    "organization_identifier": tenant_ident,
                    "board_identifier": tenant_ident,
                    "confidence": 0.95,
                    "evidence": [f"https://{provider}.example/{tenant_ident}"],
                    "first_seen_at": "2026-01-01T00:00:00Z",
                    "last_seen_at": "2026-01-01T00:00:00Z",
                })

            upsert(connection, m.jobs, {
                "id": "job-a1", "company_id": "company-a", "requisition": "424242",
                "title": "Platform Engineer", "description": "Build reliable services.",
                "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.jobs, {
                "id": "job-a2", "company_id": "company-a", "requisition": "424242",
                "title": "Platform Engineer", "description": "Build reliable services.",
                "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.jobs, {
                "id": "job-b1", "company_id": "company-b", "requisition": "424242",
                "title": "Platform Engineer", "description": "Build reliable services.",
                "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })

            # Equivalent canonical Greenhouse URL spellings on job-a1 and job-a2,
            # including an opaque stored requisition key on route-gh-a1.
            upsert(connection, m.routes, {
                "id": "route-gh-a1", "job_id": "job-a1", "company_id": "company-a",
                "provider": "greenhouse", "tenant": "acme",
                "requisition": "redirect-opaque-sha256-placeholder",
                "url": "https://job-boards.greenhouse.io/Acme/jobs/424242",
            })
            upsert(connection, m.routes, {
                "id": "route-gh-a2", "job_id": "job-a2", "company_id": "company-a",
                "provider": "greenhouse", "tenant": "acme",
                "requisition": "424242",
                "url": "https://boards.greenhouse.io/acme/jobs/424242",
            })
            # Same company, same provider, same native requisition, DIFFERENT verified tenant
            upsert(connection, m.routes, {
                "id": "route-gh-a1-eu", "job_id": "job-a1", "company_id": "company-a",
                "provider": "greenhouse", "tenant": "acme-eu",
                "requisition": "424242",
                "url": "https://boards.greenhouse.io/acme-eu/jobs/424242",
            })
            # Lever /apply vs canonical URL spelling
            upsert(connection, m.routes, {
                "id": "route-lever-a1", "job_id": "job-a1", "company_id": "company-a",
                "provider": "lever", "tenant": "global:acme",
                "requisition": "redirect-lever-opaque",
                "url": "https://jobs.lever.co/acme/123E4567-E89B-12D3-A456-426614174000/apply",
            })
            upsert(connection, m.routes, {
                "id": "route-lever-a2", "job_id": "job-a2", "company_id": "company-a",
                "provider": "lever", "tenant": "global:acme",
                "requisition": "123e4567-e89b-12d3-a456-426614174000",
                "url": "https://jobs.lever.co/acme/123e4567-e89b-12d3-a456-426614174000",
            })
            # Same requisition ("424242") on different provider (ashby) and different tenant (beta)
            upsert(connection, m.routes, {
                "id": "route-ashby-a1", "job_id": "job-a1", "company_id": "company-a",
                "provider": "ashby", "tenant": "acme",
                "requisition": "424242",
                "url": "https://jobs.ashbyhq.com/acme/424242",
            })
            upsert(connection, m.routes, {
                "id": "route-gh-b1", "job_id": "job-b1", "company_id": "company-b",
                "provider": "greenhouse", "tenant": "beta",
                "requisition": "424242",
                "url": "https://boards.greenhouse.io/beta/jobs/424242",
            })
            # Unresolved / opaque / non-ATS / invalid-raw routes that must NOT project canonical_ats_identity
            upsert(connection, m.routes, {
                "id": "route-gh-opaque-url", "job_id": "job-a1", "company_id": "company-a",
                "provider": "greenhouse", "tenant": "acme",
                "requisition": "redirect-no-job-id-in-url",
                "url": "https://boards.greenhouse.io/acme",
            })
            upsert(connection, m.routes, {
                "id": "route-ashby-opaque-req", "job_id": "job-a1", "company_id": "company-a",
                "provider": "ashby", "tenant": "acme",
                "requisition": "redirect-ashby-opaque",
                "url": "https://jobs.ashbyhq.com/acme/424242",
            })
            upsert(connection, m.routes, {
                "id": "route-gh-unicode-url", "job_id": "job-a1", "company_id": "company-a",
                "provider": "greenhouse", "tenant": "acme",
                "requisition": "424242-unicode",
                "url": "https://boards.greenhouse.io/acme\u200b/jobs/424242",
            })
            upsert(connection, m.routes, {
                "id": "route-mock-ats", "job_id": "job-a1", "company_id": "company-a",
                "provider": "mock-ats", "tenant": "acme",
                "requisition": "424242",
                "url": "https://mock-ats.local/acme/424242",
            })
            upsert(connection, m.routes, {
                "id": "route-employer", "job_id": "job-a1", "company_id": "company-a",
                "provider": "employer", "tenant": "",
                "requisition": "424242",
                "url": "https://careers.acme.test/jobs/424242",
            })
            upsert(connection, m.routes, {
                "id": "route-agg", "job_id": "job-a1", "company_id": "company-a",
                "provider": "yubhub", "tenant": "yubhub",
                "requisition": "424242",
                "url": "https://yubhub.example/jobs/424242",
            })

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _persisted_snapshot(self):
        with self.store.engine.connect() as connection:
            routes = [
                dict(row)
                for row in connection.execute(
                    select(m.routes).order_by(m.routes.c.id)
                ).mappings()
            ]
            audit_count = connection.execute(
                select(func.count()).select_from(m.audit)
            ).scalar_one()
        return routes, audit_count

    def test_canonical_ats_identity_projection_and_stability(self):
        before_routes, before_audit_count = self._persisted_snapshot()
        unprojected_routes_a1 = load_job_routes(self.store, "job-a1", self.profile["id"])
        unprojected_plan_a1 = plan_application_routes(unprojected_routes_a1, "ALL_DISTINCT")
        expected_underlying_keys = {
            opt["preferred_route"]["id"]: opt["underlying_key"]
            for opt in unprojected_plan_a1["all_options"]
        }
        expected_admission_digests = {
            route["id"]: _route_digest(route)
            for route in unprojected_routes_a1
        }
        unprojected_job_a1 = self.store.job("job-a1", self.profile["id"])
        unprojected_job_a1["routes"] = unprojected_routes_a1
        expected_alignment_fp = target_fingerprint(unprojected_job_a1)
        expected_preview_fp = cover_letter_preview_fingerprint_for_store(self.store, unprojected_job_a1)

        with TestClient(create_app(self.store, "http://127.0.0.1:0", self.root / "out")) as client:
            routes_a1 = client.get(f"/jobs/job-a1/routes?profile_id={self.profile['id']}")
            self.assertEqual(routes_a1.status_code, 200)
            routes_a1_json = routes_a1.json()

            routes_a2 = client.get(f"/jobs/job-a2/routes?profile_id={self.profile['id']}")
            self.assertEqual(routes_a2.status_code, 200)
            routes_a2_json = routes_a2.json()

            routes_b1 = client.get(f"/jobs/job-b1/routes?profile_id={self.profile['id']}")
            self.assertEqual(routes_b1.status_code, 200)
            routes_b1_json = routes_b1.json()

            detail_a1 = client.get(f"/jobs/job-a1?profile_id={self.profile['id']}")
            self.assertEqual(detail_a1.status_code, 200)
            detail_a1_json = detail_a1.json()

        # Index projected routes by id from GET /jobs/{id}/routes (all_options & selected)
        by_id_a1 = {
            alias["id"]: alias
            for opt in routes_a1_json["all_options"]
            for alias in opt["aliases"]
        }
        selected_by_id_a1 = {
            opt["preferred_route"]["id"]: opt["preferred_route"]
            for opt in routes_a1_json["selected"]
        }
        by_id_a2 = {
            alias["id"]: alias
            for opt in routes_a2_json["all_options"]
            for alias in opt["aliases"]
        }
        by_id_b1 = {
            alias["id"]: alias
            for opt in routes_b1_json["all_options"]
            for alias in opt["aliases"]
        }
        detail_by_id_a1 = {route["id"]: route for route in detail_a1_json["routes"]}

        # 1. Equivalent canonical URL spellings share the projected tuple (4 keys, exact company_id)
        expected_gh_identity = {
            "company_id": "company-a",
            "provider": "greenhouse",
            "tenant": "acme",
            "requisition": "424242",
        }
        self.assertEqual(by_id_a1["route-gh-a1"].get("canonical_ats_identity"), expected_gh_identity)
        self.assertEqual(selected_by_id_a1["route-gh-a1"].get("canonical_ats_identity"), expected_gh_identity)
        self.assertEqual(detail_by_id_a1["route-gh-a1"].get("canonical_ats_identity"), expected_gh_identity)
        self.assertEqual(by_id_a2["route-gh-a2"].get("canonical_ats_identity"), expected_gh_identity)

        expected_lever_identity = {
            "company_id": "company-a",
            "provider": "lever",
            "tenant": "global:acme",
            "requisition": "123e4567-e89b-12d3-a456-426614174000",
        }
        self.assertEqual(by_id_a1["route-lever-a1"].get("canonical_ats_identity"), expected_lever_identity)
        self.assertEqual(by_id_a2["route-lever-a2"].get("canonical_ats_identity"), expected_lever_identity)

        # 2. Same requisition with different verified provider or different verified tenant do not share it
        ashby_identity = by_id_a1["route-ashby-a1"].get("canonical_ats_identity")
        beta_identity = by_id_b1["route-gh-b1"].get("canonical_ats_identity")
        same_company_other_tenant_identity = by_id_a1["route-gh-a1-eu"].get("canonical_ats_identity")
        self.assertIsNotNone(ashby_identity)
        self.assertIsNotNone(beta_identity)
        self.assertEqual(same_company_other_tenant_identity, {
            "company_id": "company-a",
            "provider": "greenhouse",
            "tenant": "acme-eu",
            "requisition": "424242",
        })
        self.assertNotEqual(same_company_other_tenant_identity, expected_gh_identity)
        self.assertNotEqual(ashby_identity, expected_gh_identity)
        self.assertNotEqual(beta_identity, expected_gh_identity)
        self.assertEqual(ashby_identity["requisition"], "424242")
        self.assertEqual(beta_identity["requisition"], "424242")

        # 3. Unresolved / opaque / invalid-raw / unsupported-normalizer / non-ATS routes keep projection absent
        for absent_id in (
            "route-gh-opaque-url",
            "route-ashby-opaque-req",
            "route-gh-unicode-url",
            "route-mock-ats",
            "route-employer",
            "route-agg",
        ):
            self.assertNotIn("canonical_ats_identity", by_id_a1[absent_id])
            self.assertNotIn("canonical_ats_identity", detail_by_id_a1[absent_id])

        # Control-char / Unicode raw route guard rejects alias before URL parsing
        self.assertIsNone(canonical_ats_identity({
            "authority": "VERIFIED_ATS",
            "company_id": "company-a",
            "provider": "greenhouse",
            "tenant": "acme",
            "url": "https://boards.greenhouse.io/acme/jobs/424242\x00",
        }))

        # 4. Prior route-plan underlying_key, admission digest, fingerprints, load_job_routes, and GET read-only invariants
        self.assertEqual(routes_a1_json["distinct_count"], unprojected_plan_a1["distinct_count"])
        for opt in routes_a1_json["all_options"]:
            pref = opt["preferred_route"]
            self.assertEqual(opt["underlying_key"], expected_underlying_keys[pref["id"]])
            for alias in opt["aliases"]:
                self.assertEqual(route_underlying_key(alias), route_underlying_key(
                    next(r for r in unprojected_routes_a1 if r["id"] == alias["id"])
                ))
                self.assertEqual(_route_digest(alias), expected_admission_digests[alias["id"]])

        self.assertEqual(detail_a1_json["alignment_fingerprint"], expected_alignment_fp)
        self.assertEqual(detail_a1_json["cover_letter_preview_fingerprint"], expected_preview_fp)
        for route in load_job_routes(self.store, "job-a1", self.profile["id"]):
            self.assertNotIn("canonical_ats_identity", route)

        after_routes, after_audit_count = self._persisted_snapshot()
        self.assertEqual(after_routes, before_routes)
        self.assertEqual(after_audit_count, before_audit_count)


if __name__ == "__main__":
    unittest.main()
