"""Focused SQLite integration tests for /company-sources/view pagination."""
import copy
import json
import base64
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import event, func, select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery import sources
from services.company_discovery.company_context import save_company_context
from services.company_discovery.domains import record_company_domain
from services.company_discovery.quality import record_observation
from services.matching.engine import CATEGORY_THRESHOLDS
from tests.integration.test_spine import PROFILE


class CompanySourceViewPaginationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        other_profile = copy.deepcopy(PROFILE)
        other_profile["id"] = "other-profile"
        other_profile["email"] = "other@example.invalid"
        self.store.save_profile(other_profile)
        with self.store.engine.begin() as c:
            upsert(c, m.companies, {"id": "acme-1", "name": "Acme", "domain": "acme1.example"})
            upsert(c, m.companies, {"id": "acme-2", "name": "Acme", "domain": "acme2.example"})
            upsert(c, m.companies, {"id": "beta", "name": "Beta", "domain": "beta.example"})
            upsert(c, m.companies, {"id": "zeta", "name": "Zeta", "domain": "zeta.example"})
        self.app = create_app(self.store, "http://127.0.0.1:8090", self.root, operation_mode="FIXTURE")

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _add_source(self, company_id, portal):
        return sources.upsert_company_job_source(
            self.store,
            company_id=company_id,
            provider="rss",
            tenant_identifier=f"{company_id}-{portal}",
            career_url=f"https://{company_id}.example/{portal}",
            feed_url=f"https://{company_id}.example/{portal}/jobs.xml",
            collection_strategy="RSS",
            discovered_automatically=True,
            confidence=0.88,
        )

    def _add_job(self, source, job_id, *, score=None):
        version = self.store.profile("fixture")["version"]
        with self.store.engine.begin() as c:
            upsert(c, m.jobs, {
                "id": job_id, "company_id": source["company_id"], "requisition": job_id,
                "title": "Engineer", "description": "Python", "skills": ["Python"],
                "location": "Unknown", "remote_type": "UNKNOWN", "attributes": {},
            })
            upsert(c, m.postings, {
                "id": f"posting-{job_id}", "job_id": job_id,
                "source": "company-feed:" + source["id"], "source_job_id": job_id,
                "source_url": source["feed_url"],
                "application_url": f"https://careers.example/jobs/{job_id}",
                "raw": {"id": job_id}, "fetched_at": "2026-10-02T00:00:00Z",
            })
            if score is not None:
                upsert(c, m.matches, {
                    "id": f"{job_id}-{version}", "job_id": job_id,
                    "profile_id": "fixture", "profile_version": version, "score": score,
                    "missing": [], "components": {},
                })

    def test_legacy_response_preserved_without_pagination_params(self):
        s1 = self._add_source("acme-1", "eng")
        s2 = self._add_source("beta", "eng")
        client = TestClient(self.app)
        resp = client.get("/company-sources/view", params={"profile_id": "fixture"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(set(body.keys()), {"company_sources"})
        self.assertEqual([row["id"] for row in body["company_sources"]], [s1["id"], s2["id"]])

    def test_stable_tie_pagination_bounds_enrichment_and_total_count(self):
        s_a1 = self._add_source("acme-1", "a")
        s_a2 = self._add_source("acme-1", "b")
        s_a3 = self._add_source("acme-2", "a")
        s_b = self._add_source("beta", "eng")
        s_z = self._add_source("zeta", "eng")
        all_sources = [s_a1, s_a2, s_a3, s_b, s_z]
        expected_order = [
            row["id"] for row in sorted(
                [
                    {"id": s_a1["id"], "name": "Acme"},
                    {"id": s_a2["id"], "name": "Acme"},
                    {"id": s_a3["id"], "name": "Acme"},
                    {"id": s_b["id"], "name": "Beta"},
                    {"id": s_z["id"], "name": "Zeta"},
                ],
                key=lambda item: (item["name"], item["id"]),
            )
        ]

        minimum = next(score for score, cat, _ in CATEGORY_THRESHOLDS if cat == "POSSIBLE")
        for idx, src in enumerate(all_sources):
            self._add_job(src, f"job-{idx}-a", score=minimum)
            self._add_job(src, f"job-{idx}-b", score=minimum - 0.05)
        record_company_domain(self.store, "acme-1", "acme1.example", "VERIFIED_EXISTING_DOMAIN", ["verified"])
        save_company_context(
            self.store, s_z["id"],
            text="Zeta context", source_url="https://zeta.example/about", request_id="ctx-req-1",
        )

        with self.store.engine.connect() as c:
            before_audit = c.execute(select(func.count()).select_from(m.audit)).scalar_one()
            before_sources = c.execute(select(func.count()).select_from(m.company_sources)).scalar_one()

        client = TestClient(self.app)
        seen_ids = []
        cursor = None
        page_sizes = []
        enriched_context_ids = []

        from services.company_discovery import company_context as cc_mod
        orig_contexts = cc_mod.list_company_contexts_page

        def tracked_contexts(store, source_id, **kwargs):
            enriched_context_ids.append(source_id)
            return orig_contexts(store, source_id, **kwargs)

        with patch("services.company_discovery.company_context.list_company_contexts_page", side_effect=tracked_contexts):
            for page_index in range(3):
                params = {"profile_id": "fixture", "limit": 2}
                if cursor is not None:
                    params["cursor"] = cursor
                resp = client.get("/company-sources/view", params=params)
                self.assertEqual(resp.status_code, 200)
                body = resp.json()
                self.assertEqual(body["total_count"], 5)
                self.assertEqual(body["limit"], 2)
                rows = body["company_sources"]
                page_sizes.append(len(rows))
                seen_ids.extend(row["id"] for row in rows)
                for row in rows:
                    self.assertEqual(row["jobs_found"], 2)
                    self.assertEqual(row["relevant_jobs"], 1)
                if page_index < 2:
                    self.assertTrue(body["has_more"])
                    self.assertIsInstance(body["next_cursor"], str)
                    cursor = body["next_cursor"]
                else:
                    self.assertFalse(body["has_more"])
                    self.assertIsNone(body["next_cursor"])

        self.assertEqual(page_sizes, [2, 2, 1])
        self.assertEqual(seen_ids, expected_order)
        self.assertEqual(enriched_context_ids, expected_order)

        with self.store.engine.connect() as c:
            after_audit = c.execute(select(func.count()).select_from(m.audit)).scalar_one()
            after_sources = c.execute(select(func.count()).select_from(m.company_sources)).scalar_one()
        self.assertEqual(after_audit, before_audit)
        self.assertEqual(after_sources, before_sources)

        from services.audit_history import record_company_source_enrolled
        with self.store.engine.begin() as c:
            record_company_source_enrolled(c, "fixture", "acme-1", s_a1["id"])
            record_company_source_enrolled(c, "fixture", "zeta", s_z["id"])

        bound_audit_params = []

        def capture_params(_conn, _cursor, statement, parameters, _context, _executemany):
            if "audit" in statement and isinstance(parameters, (tuple, list)):
                bound_audit_params.append(list(parameters))

        event.listen(self.store.engine, "before_cursor_execute", capture_params)
        try:
            page1_resp = client.get("/company-sources/view", params={"profile_id": "fixture", "limit": 2})
        finally:
            event.remove(self.store.engine, "before_cursor_execute", capture_params)

        self.assertEqual(page1_resp.status_code, 200)
        page1_rows = page1_resp.json()["company_sources"]
        self.assertTrue(any("acme-1" in params for params in bound_audit_params))
        self.assertFalse(any("zeta" in params for params in bound_audit_params))
        self.assertTrue(all(
            row["profile_company_associated"] == (row["company_id"] == "acme-1")
            for row in page1_rows
        ))

        legacy_rows = client.get("/company-sources/view", params={"profile_id": "fixture"}).json()["company_sources"]
        self.assertEqual(
            [row["profile_company_associated"] for row in legacy_rows[:2]],
            [row["profile_company_associated"] for row in page1_rows],
        )
        self.assertTrue(next(row for row in legacy_rows if row["company_id"] == "zeta")["profile_company_associated"])

    def test_cursor_scope_validation_and_bounds(self):
        self._add_source("acme-1", "eng")
        self._add_source("beta", "eng")
        client = TestClient(self.app)

        self.assertEqual(client.get("/company-sources/view", params={"limit": 0}).status_code, 422)
        self.assertEqual(client.get("/company-sources/view", params={"limit": 101}).status_code, 422)

        page1 = client.get("/company-sources/view", params={"profile_id": "fixture", "limit": 1})
        self.assertEqual(page1.status_code, 200)
        cursor = page1.json()["next_cursor"]
        self.assertTrue(cursor)

        # Cross-profile or unscoped cursor must be rejected.
        self.assertEqual(
            client.get("/company-sources/view", params={"profile_id": "other-profile", "cursor": cursor}).status_code,
            422,
        )
        self.assertEqual(
            client.get("/company-sources/view", params={"cursor": cursor}).status_code,
            422,
        )
        self.assertEqual(
            client.get("/company-sources/view", params={"profile_id": "fixture", "cursor": "not-valid-base64!"}).status_code,
            422,
        )

        # Cursor pointing past available results must return 409.
        from apps.api.main import _company_sources_pagination_scope, _encode_company_sources_cursor
        past_end = _encode_company_sources_cursor(_company_sources_pagination_scope("fixture"), 99)
        self.assertEqual(
            client.get("/company-sources/view", params={"profile_id": "fixture", "cursor": past_end}).status_code,
            409,
        )

        # Tampered cursor payload is rejected.
        tampered = base64.urlsafe_b64encode(json.dumps({"v": 2, "scope": "x", "offset": 1}).encode()).decode("ascii")
        self.assertEqual(
            client.get("/company-sources/view", params={"profile_id": "fixture", "cursor": tampered}).status_code,
            422,
        )

    def test_scaled_history_enrichment_has_sql_limit_and_per_source_cap(self):
        sources = [self._add_source("acme-1", f"scale-{index}") for index in range(6)]
        with self.store.engine.begin() as connection:
            for source in sources:
                for index in range(35):
                    upsert(connection, m.audit, {
                        "id": f"history-{source['id']}-{index}",
                        "entity_id": source["company_id"],
                        "action": "COMPANY_SOURCE_REFRESHED",
                        "timestamp": f"2026-12-{index + 1:02d}T00:00:00+00:00",
                        "payload": {"company_source_id": source["id"]},
                    })
                for index, available in enumerate((False, True, False)):
                    record_observation(
                        connection,
                        company_source_id=source["id"],
                        observed_at=f"2026-12-01T00:00:0{index}+00:00",
                        succeeded=True,
                        available=available,
                        source_endpoint=source["endpoint"],
                    )

        bounded_queries = {"audit": [], "availability": []}

        def capture_event_query(_conn, _cursor, statement, parameters, _context, _executemany):
            normalized = statement.lower()
            if "row_number() over" not in normalized:
                return
            if "audit" in normalized:
                bounded_queries["audit"].append((statement, parameters))
            if "source_quality_observations" in normalized:
                bounded_queries["availability"].append((statement, parameters))

        event.listen(self.store.engine, "before_cursor_execute", capture_event_query)
        try:
            response = TestClient(self.app).get(
                "/company-sources/view", params={"profile_id": "fixture", "limit": 2},
            )
        finally:
            event.remove(self.store.engine, "before_cursor_execute", capture_event_query)

        self.assertEqual(response.status_code, 200)
        rows = response.json()["company_sources"]
        self.assertEqual(len(rows), 2)
        self.assertEqual([len(row["provenance"]["events"]) for row in rows], [20, 20])
        self.assertTrue(all(row["status"] == "COMPANY_SOURCE_REVIEW_REQUIRED" for row in rows))
        self.assertEqual(len({row["id"] for row in rows}), 2)
        self.assertEqual(rows[0]["provenance"]["events"][0]["details"]["company_source_id"], rows[0]["id"])
        self.assertEqual(len(bounded_queries["audit"]), 1)
        self.assertEqual(len(bounded_queries["availability"]), 1)
        audit_sql, audit_parameters = bounded_queries["audit"][0]
        availability_sql, availability_parameters = bounded_queries["availability"][0]
        self.assertIn("LIMIT", audit_sql.upper())
        self.assertIn("LIMIT", availability_sql.upper())
        audit_values = audit_parameters if isinstance(audit_parameters, (tuple, list)) else audit_parameters.values()
        availability_values = (
            availability_parameters
            if isinstance(availability_parameters, (tuple, list))
            else availability_parameters.values()
        )
        self.assertIn(40, audit_values)
        self.assertIn(2, availability_values)
