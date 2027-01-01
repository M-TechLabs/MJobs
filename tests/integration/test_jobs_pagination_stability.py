"""Server-side pagination stability tests for MJ-REQ-232 on GET /jobs.

Real UI consumption: apps/web/src/main.tsx (loadJobs) queries GET /jobs?... with
bounded default pages and forwards `cursor` only on explicit "Load more jobs"
actions, resetting pagination state whenever filters, profile, or sort change.
Unlike GET /profiles/{profile_id}/job-inventory (already covered by
tests/integration/test_persisted_job_inventory.py), GET /jobs supports filtered,
sorted, profile- and saved-search-scoped pages.
"""
import base64
import json
from pathlib import Path
import tempfile
import unittest

from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import event, func, insert, select

from apps.api.main import JobsListQuery, create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE


class JobsPaginationStabilityTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-jobs-pagination-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'jobs-pagination.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.profile_version = self.store.save_profile(dict(PROFILE))
        self.client = TestClient(
            create_app(
                self.store,
                "http://127.0.0.1:1",
                self.root,
                "redis://127.0.0.1:1/0",
                operation_mode="FIXTURE",
            )
        )
        self.addCleanup(self.client.close)

    def _seed_synthetic_jobs(self, specs):
        with self.store.engine.begin() as connection:
            companies_seen = set()
            company_rows = []
            jobs_rows = []
            route_rows = []
            posting_rows = []
            match_rows = []
            timestamp = now()
            for index, spec in enumerate(specs):
                job_id = spec["id"]
                company_id = spec.get("company_id", "pagination-company")
                company_name = spec.get("company_name", "Pagination Fixture Co")
                if company_id not in companies_seen:
                    companies_seen.add(company_id)
                    company_rows.append({
                        "id": company_id,
                        "name": company_name,
                        "domain": f"{company_id}.example.test",
                        "parent_company_id": None,
                        "relationship_type": None,
                    })
                jobs_rows.append({
                    "id": job_id,
                    "company_id": company_id,
                    "requisition": job_id,
                    "title": spec["title"],
                    "description": spec.get("description", "Synthetic pagination fixture role"),
                    "skills": spec.get("skills", ["Python"]),
                    "location": spec.get("location", "Remote"),
                    "remote_type": spec.get("remote_type", "REMOTE"),
                    "attributes": spec.get("attributes", {}),
                })
                route_rows.append({
                    "id": f"route-{job_id}",
                    "job_id": job_id,
                    "company_id": company_id,
                    "provider": spec.get("provider", "mock-ats"),
                    "tenant": "pagination",
                    "requisition": job_id,
                    "url": f"http://127.0.0.1:1/mock/ats/apply/{index}",
                })
                posting_rows.append({
                    "id": f"posting-{job_id}",
                    "job_id": job_id,
                    "source": "synthetic-pagination",
                    "source_job_id": job_id,
                    "source_url": f"http://127.0.0.1:1/mock/jobs/{index}",
                    "application_url": f"http://127.0.0.1:1/mock/ats/apply/{index}",
                    "raw": {"title": spec["title"]},
                    "fetched_at": timestamp,
                })
                if "score" in spec:
                    match_rows.append({
                        "id": f"match-{job_id}",
                        "job_id": job_id,
                        "profile_id": PROFILE["id"],
                        "profile_version": self.profile_version,
                        "score": spec["score"],
                        "components": {},
                        "missing": [],
                    })
            connection.execute(insert(m.companies), company_rows)
            connection.execute(insert(m.jobs), jobs_rows)
            connection.execute(insert(m.routes), route_rows)
            connection.execute(insert(m.postings), posting_rows)
            if match_rows:
                connection.execute(insert(m.matches), match_rows)

    def _collect_all_pages(self, params, *, expected_page_size):
        seen_ids = []
        cursor = None
        while True:
            page_params = {**params}
            if cursor is not None:
                page_params["cursor"] = cursor
            response = self.client.get("/jobs", params=page_params)
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            page_ids = [row["id"] for row in body["jobs"]]
            self.assertLessEqual(len(page_ids), expected_page_size)
            self.assertTrue(set(seen_ids).isdisjoint(page_ids), f"Overlap detected: {page_ids}")
            seen_ids.extend(page_ids)
            cursor = body["next_cursor"]
            self.assertEqual(body["has_more"], cursor is not None)
            if cursor is None:
                break
        return seen_ids

    def test_jobs_endpoint_bounds_default_limit_and_rejects_invalid_limits(self):
        specs = [
            {
                "id": f"page-bound-{index:03d}",
                "title": f"Backend Engineer {index:03d}",
                "remote_type": "REMOTE",
                "score": 80,
            }
            for index in range(505)
        ]
        self._seed_synthetic_jobs(specs)

        # Matches apps/web/src/main.tsx loadJobs default request (omits limit -> bounded to 200).
        default_page = self.client.get("/jobs", params={"profile_id": PROFILE["id"]})
        self.assertEqual(default_page.status_code, 200, default_page.text)
        default_body = default_page.json()
        self.assertEqual(len(default_body["jobs"]), 200)
        self.assertIs(default_body["has_more"], True)
        self.assertIsInstance(default_body["next_cursor"], str)

        # Max page size 500 still bounds each response and reaches the tail via cursor.
        all_ids = self._collect_all_pages(
            {"profile_id": PROFILE["id"], "limit": 500},
            expected_page_size=500,
        )
        self.assertEqual(all_ids, [spec["id"] for spec in specs])

        for bad_limit in (0, -1, 501, "not-an-int"):
            with self.subTest(limit=bad_limit):
                response = self.client.get(
                    "/jobs",
                    params={"profile_id": PROFILE["id"], "limit": bad_limit},
                )
                self.assertEqual(response.status_code, 422, response.text)

    def test_jobs_endpoint_consecutive_pages_preserve_filters_and_tie_order(self):
        # 7 matching jobs (5 sharing tied score=90 and tied title across the limit=3 boundary)
        # plus 2 non-matching jobs that filters must exclude across every page.
        matching_specs = [
            {
                "id": "job-a", "title": "Backend Platform Engineer", "remote_type": "REMOTE",
                "score": 95, "company_id": "co-a", "company_name": "Acme",
                "attributes": {"reported_posted_at": "2026-10-05T12:00:00Z", "salary_min": 140000, "salary_max": 160000, "salary_currency": "USD", "salary_period": "YEAR"},
            },
            {
                "id": "job-b", "title": "Backend Core Engineer", "remote_type": "REMOTE",
                "score": 90, "company_id": "co-b", "company_name": "Beta",
                "attributes": {"reported_posted_at": "2026-10-04T12:00:00Z", "salary_min": 120000, "salary_max": 140000, "salary_currency": "USD", "salary_period": "YEAR"},
            },
            {
                "id": "job-c", "title": "Backend Core Engineer", "remote_type": "REMOTE",
                "score": 90, "company_id": "co-b", "company_name": "Beta",
                "attributes": {"reported_posted_at": "2026-10-04T12:00:00Z", "salary_min": 120000, "salary_max": 140000, "salary_currency": "USD", "salary_period": "YEAR"},
            },
            {
                "id": "job-d", "title": "Backend Core Engineer", "remote_type": "REMOTE",
                "score": 90, "company_id": "co-b", "company_name": "Beta",
                "attributes": {"reported_posted_at": "2026-10-04T12:00:00Z", "salary_min": 120000, "salary_max": 140000, "salary_currency": "USD", "salary_period": "YEAR"},
            },
            {
                "id": "job-e", "title": "Backend Core Engineer", "remote_type": "REMOTE",
                "score": 90, "company_id": "co-b", "company_name": "Beta",
                "attributes": {"reported_posted_at": "2026-10-04T12:00:00Z", "salary_min": 120000, "salary_max": 140000, "salary_currency": "USD", "salary_period": "YEAR"},
            },
            {
                "id": "job-f", "title": "Backend Core Engineer", "remote_type": "REMOTE",
                "score": 90, "company_id": "co-c", "company_name": "Gamma",
                "attributes": {"reported_posted_at": "2026-10-03T12:00:00Z", "salary_min": 110000, "salary_max": 130000, "salary_currency": "USD", "salary_period": "YEAR"},
            },
            {
                "id": "job-g", "title": "Backend Systems Engineer", "remote_type": "REMOTE",
                "score": 70, "company_id": "co-d", "company_name": "Delta",
                "attributes": {"reported_posted_at": "2026-10-02T12:00:00Z", "salary_min": 100000, "salary_max": 120000, "salary_currency": "USD", "salary_period": "YEAR"},
            },
        ]
        excluded_specs = [
            {"id": "job-x-onsite", "title": "Backend Onsite Engineer", "remote_type": "ONSITE", "score": 99},
            {"id": "job-y-title", "title": "Frontend Designer", "remote_type": "REMOTE", "score": 99},
        ]
        self._seed_synthetic_jobs(matching_specs + excluded_specs)

        for sort_mode, expected_order in (
            ("score", ["job-a", "job-b", "job-c", "job-d", "job-e", "job-f", "job-g"]),
            ("newest", ["job-a", "job-b", "job-c", "job-d", "job-e", "job-f", "job-g"]),
            ("company", ["job-a", "job-b", "job-c", "job-d", "job-e", "job-g", "job-f"]),
            ("title", ["job-b", "job-c", "job-d", "job-e", "job-f", "job-a", "job-g"]),
            ("salary_high", ["job-a", "job-b", "job-c", "job-d", "job-e", "job-f", "job-g"]),
        ):
            with self.subTest(sort=sort_mode):
                collected = self._collect_all_pages(
                    {
                        "profile_id": PROFILE["id"],
                        "q": "Backend",
                        "remote_type": "REMOTE",
                        "sort": sort_mode,
                        "limit": 3,
                    },
                    expected_page_size=3,
                )
                self.assertEqual(collected, expected_order)

        # Exact boundary check: 6 matching rows with limit=3 terminates cleanly on page 2.
        page1 = self.client.get(
            "/jobs",
            params={"profile_id": PROFILE["id"], "q": "Backend", "remote_type": "REMOTE", "company": "Beta", "limit": 2},
        )
        self.assertEqual(page1.status_code, 200, page1.text)
        body1 = page1.json()
        self.assertEqual([row["id"] for row in body1["jobs"]], ["job-b", "job-c"])
        self.assertIs(body1["has_more"], True)
        page2 = self.client.get(
            "/jobs",
            params={
                "profile_id": PROFILE["id"],
                "q": "Backend",
                "remote_type": "REMOTE",
                "company": "Beta",
                "limit": 2,
                "cursor": body1["next_cursor"],
            },
        )
        self.assertEqual(page2.status_code, 200, page2.text)
        body2 = page2.json()
        self.assertEqual([row["id"] for row in body2["jobs"]], ["job-d", "job-e"])
        self.assertIs(body2["has_more"], False)
        self.assertIsNone(body2["next_cursor"])

    def test_jobs_endpoint_saved_search_scope_and_capability_filter_preserve_pagination(self):
        matching_specs = [
            {"id": f"saved-{index:02d}", "title": "Backend Python Role", "remote_type": "REMOTE", "score": 85}
            for index in range(5)
        ]
        excluded_specs = [
            {"id": "saved-excluded", "title": "Frontend Role", "remote_type": "REMOTE", "score": 99},
        ]
        self._seed_synthetic_jobs(matching_specs + excluded_specs)
        save_search_profile(
            self.store,
            {
                "id": "backend-saved",
                "profile_id": PROFILE["id"],
                "name": "Backend Python",
                "enabled": False,
                "include_titles": ["Backend"],
                "remote": "REQUIRED",
                "employment_types": [],
                "source_ids": [],
                "job_filters": {"q": "", "remote_type": "", "provider": "", "sort": "score"},
            },
        )

        collected = self._collect_all_pages(
            {
                "profile_id": PROFILE["id"],
                "search_profile_id": "backend-saved",
                "application_capability": "FIXTURE_ONLY",
                "sort": "score",
                "limit": 2,
            },
            expected_page_size=2,
        )
        self.assertEqual(collected, [f"saved-{index:02d}" for index in range(5)])

        page1 = self.client.get(
            "/jobs",
            params={
                "profile_id": PROFILE["id"],
                "search_profile_id": "backend-saved",
                "sort": "score",
                "limit": 2,
            },
        )
        self.assertEqual(page1.status_code, 200, page1.text)
        body1 = page1.json()
        self.assertEqual(body1["membership_context"]["search_profile_id"], "backend-saved")

        # Saved search scope + sort="newest" also traverses all pages without overlap.
        newest_ids = self._collect_all_pages(
            {
                "profile_id": PROFILE["id"],
                "search_profile_id": "backend-saved",
                "sort": "newest",
                "limit": 2,
            },
            expected_page_size=2,
        )
        self.assertEqual(newest_ids, [f"saved-{index:02d}" for index in range(5)])

        # Cursor bound to saved-search scope must fail closed if search_profile_id is dropped.
        dropped_scope = self.client.get(
            "/jobs",
            params={"profile_id": PROFILE["id"], "sort": "score", "limit": 2, "cursor": body1["next_cursor"]},
        )
        self.assertEqual(dropped_scope.status_code, 422, dropped_scope.text)

    def test_jobs_endpoint_saved_filter_omission_and_empty_override_keep_cursor_scopes_distinct(self):
        self._seed_synthetic_jobs([
            {"id": "saved-remote-a", "title": "Role A", "remote_type": "REMOTE", "score": 90},
            {"id": "saved-remote-b", "title": "Role B", "remote_type": "REMOTE", "score": 80},
            {"id": "saved-onsite-a", "title": "Role C", "remote_type": "ONSITE", "score": 70},
            {"id": "saved-onsite-b", "title": "Role D", "remote_type": "ONSITE", "score": 60},
        ])
        save_search_profile(
            self.store,
            {
                "id": "remote-saved",
                "profile_id": PROFILE["id"],
                "name": "Remote roles",
                "enabled": False,
                "include_titles": [],
                "remote": "ANY",
                "employment_types": [],
                "source_ids": [],
                "job_filters": {"q": "", "remote_type": "REMOTE", "provider": "", "sort": "score"},
            },
        )
        common = {
            "profile_id": PROFILE["id"],
            "search_profile_id": "remote-saved",
            "sort": "score",
            "limit": 1,
        }

        inherited_first = self.client.get("/jobs", params=common)
        self.assertEqual(inherited_first.status_code, 200, inherited_first.text)
        inherited_body = inherited_first.json()
        self.assertEqual([row["id"] for row in inherited_body["jobs"]], ["saved-remote-a"])
        self.assertTrue(inherited_body["has_more"])
        inherited_next = self.client.get(
            "/jobs", params={**common, "cursor": inherited_body["next_cursor"]},
        )
        self.assertEqual(inherited_next.status_code, 200, inherited_next.text)
        self.assertEqual([row["id"] for row in inherited_next.json()["jobs"]], ["saved-remote-b"])

        cleared_params = {**common, "remote_type": ""}
        cleared_first = self.client.get("/jobs", params=cleared_params)
        self.assertEqual(cleared_first.status_code, 200, cleared_first.text)
        cleared_body = cleared_first.json()
        self.assertEqual([row["id"] for row in cleared_body["jobs"]], ["saved-remote-a"])
        self.assertTrue(cleared_body["has_more"])
        cleared_next = self.client.get(
            "/jobs", params={**cleared_params, "cursor": cleared_body["next_cursor"]},
        )
        self.assertEqual(cleared_next.status_code, 200, cleared_next.text)
        self.assertEqual([row["id"] for row in cleared_next.json()["jobs"]], ["saved-remote-b"])
        cleared_tail = self.client.get(
            "/jobs", params={**cleared_params, "cursor": cleared_next.json()["next_cursor"]},
        )
        self.assertEqual(cleared_tail.status_code, 200, cleared_tail.text)
        self.assertEqual([row["id"] for row in cleared_tail.json()["jobs"]], ["saved-onsite-a"])

        inherited_cursor_on_cleared_scope = self.client.get(
            "/jobs", params={**cleared_params, "cursor": inherited_body["next_cursor"]},
        )
        self.assertEqual(inherited_cursor_on_cleared_scope.status_code, 422)
        cleared_cursor_on_inherited_scope = self.client.get(
            "/jobs", params={**common, "cursor": cleared_body["next_cursor"]},
        )
        self.assertEqual(cleared_cursor_on_inherited_scope.status_code, 422)

    def test_jobs_endpoint_invalid_and_mismatched_cursors_fail_closed(self):
        self._seed_synthetic_jobs([
            {"id": f"guard-{index:02d}", "title": "Backend Engineer", "remote_type": "REMOTE", "score": 80}
            for index in range(5)
        ])
        self.store.save_profile({**PROFILE, "id": "other"})

        base_params = {
            "profile_id": PROFILE["id"],
            "q": "Backend",
            "remote_type": "REMOTE",
            "sort": "score",
            "limit": 2,
        }
        page1 = self.client.get("/jobs", params=base_params)
        self.assertEqual(page1.status_code, 200, page1.text)
        cursor = page1.json()["next_cursor"]
        self.assertIsNotNone(cursor)

        def encode_custom(payload):
            raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            return base64.urlsafe_b64encode(raw).decode("ascii")

        decoded_payload = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
        scope = decoded_payload["scope"]
        malformed_cursors = [
            "",
            "invalid-cursor",
            cursor[:-1],
            cursor + " ",
            encode_custom({"v": 2, "scope": scope, "offset": 2}),
            encode_custom({"v": True, "scope": scope, "offset": 2}),
            encode_custom({"v": False, "scope": scope, "offset": 2}),
            encode_custom({"v": 1.0, "scope": scope, "offset": 2}),
            encode_custom({"v": 1.5, "scope": scope, "offset": 2}),
            encode_custom({"v": 1, "scope": scope, "offset": 0}),
            encode_custom({"v": 1, "scope": scope, "offset": -2}),
            encode_custom({"v": 1, "scope": scope, "offset": True}),
            encode_custom({"v": 1, "scope": scope, "offset": 1_000_001}),
            encode_custom({"v": 1, "scope": "0" * 64, "offset": 2}),
        ]
        for bad_cursor in malformed_cursors:
            with self.subTest(cursor=bad_cursor):
                response = self.client.get("/jobs", params={**base_params, "cursor": bad_cursor})
                self.assertEqual(response.status_code, 422, response.text)

        # Changing any filter, sort, or profile invalidates the cursor instead of mixing scopes.
        for mutation in (
            {"q": "Frontend"},
            {"remote_type": "ONSITE"},
            {"sort": "title"},
            {"profile_id": "other"},
        ):
            with self.subTest(mutation=mutation):
                response = self.client.get("/jobs", params={**base_params, **mutation, "cursor": cursor})
                self.assertEqual(response.status_code, 422, response.text)

        # Distinguish missing/shrunk data at offset > 0 (409) from empty page 1 (200).
        empty_page1 = self.client.get("/jobs", params={**base_params, "q": "NonexistentKeyword"})
        self.assertEqual(empty_page1.status_code, 200, empty_page1.text)
        self.assertEqual(empty_page1.json(), {"jobs": [], "next_cursor": None, "has_more": False})

        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().values(title="Frontend Engineer"))
        shrunk = self.client.get("/jobs", params={**base_params, "cursor": cursor})
        self.assertEqual(shrunk.status_code, 409, shrunk.text)

    def test_jobs_endpoint_handles_maximum_offset_explicitly(self):
        self._seed_synthetic_jobs([
            {"id": f"maxoff-{index:02d}", "title": "Backend Engineer", "remote_type": "REMOTE", "score": 80}
            for index in range(7)
        ])
        base_params = {"profile_id": PROFILE["id"], "sort": "score", "limit": 3}
        with patch.object(JobsListQuery, "max_cursor_offset", return_value=4):
            page1 = self.client.get("/jobs", params=base_params)
            self.assertEqual(page1.status_code, 200, page1.text)
            body1 = page1.json()
            self.assertEqual([row["id"] for row in body1["jobs"]], ["maxoff-00", "maxoff-01", "maxoff-02"])
            self.assertIs(body1["has_more"], True)
            self.assertIsNotNone(body1["next_cursor"])
            self.assertNotIn("pagination_truncated", body1)

            page2 = self.client.get("/jobs", params={**base_params, "cursor": body1["next_cursor"]})
            self.assertEqual(page2.status_code, 200, page2.text)
            body2 = page2.json()
            self.assertEqual([row["id"] for row in body2["jobs"]], ["maxoff-03", "maxoff-04", "maxoff-05"])
            self.assertIs(body2["has_more"], True)
            self.assertIsNone(body2["next_cursor"])
            self.assertIs(body2["pagination_truncated"], True)

            scope = json.loads(base64.urlsafe_b64decode(body1["next_cursor"].encode("ascii")).decode("utf-8"))["scope"]
            over_cap = base64.urlsafe_b64encode(
                json.dumps({"v": 1, "scope": scope, "offset": 5}, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).decode("ascii")
            self.assertEqual(self.client.get("/jobs", params={**base_params, "cursor": over_cap}).status_code, 422)

    def test_store_jobs_deduplicates_repeated_current_matches_and_bounds_sql_pagination(self):
        self._seed_synthetic_jobs([
            {"id": f"dup-{index:02d}", "title": "Backend Engineer", "remote_type": "REMOTE", "score": 80}
            for index in range(5)
        ])
        with self.store.engine.begin() as connection:
            connection.execute(
                insert(m.matches).values(
                    id="match-dup-00-extra",
                    job_id="dup-00",
                    profile_id=PROFILE["id"],
                    profile_version=self.profile_version,
                    score=80,
                    components={},
                    missing=[],
                )
            )
            connection.execute(
                insert(m.matches).values(
                    id="match-dup-02-extra",
                    job_id="dup-02",
                    profile_id=PROFILE["id"],
                    profile_version=self.profile_version,
                    score=80,
                    components={},
                    missing=[],
                )
            )

        statements = []

        def record_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
            if "FROM canonical_jobs" in statement:
                statements.append(statement)

        event.listen(self.store.engine, "before_cursor_execute", record_sql)
        try:
            # Default profile view (row_filter active) deduplicates repeated current matches across pages.
            collected = self._collect_all_pages(
                {"profile_id": PROFILE["id"], "sort": "score", "limit": 2},
                expected_page_size=2,
            )
            default_sql_count = len(statements)
            # Common SQL path (without row_filter) uses SQL LIMIT/OFFSET directly.
            collected_sql = self._collect_all_pages(
                {"profile_id": PROFILE["id"], "sort": "score", "include_dismissed": "true", "limit": 2},
                expected_page_size=2,
            )
        finally:
            event.remove(self.store.engine, "before_cursor_execute", record_sql)

        self.assertEqual(collected, [f"dup-{index:02d}" for index in range(5)])
        self.assertEqual(collected_sql, [f"dup-{index:02d}" for index in range(5)])
        sql_only_statements = statements[default_sql_count:]
        self.assertTrue(sql_only_statements)
        self.assertTrue(any("LIMIT ?" in sql and "OFFSET ?" in sql for sql in sql_only_statements), sql_only_statements)

        with self.assertRaises(ValueError):
            self.store.jobs(profile_id=PROFILE["id"], offset=-1)
        with self.assertRaises(ValueError):
            self.store.jobs(profile_id=PROFILE["id"], offset=1_000_001)
        with self.assertRaises(ValueError):
            self.store.jobs(profile_id=PROFILE["id"], limit=None, job_ids=["dup-00"], offset=1)

    def test_application_priority_paginates_inside_ranked_500_with_ties_and_preserves_500_bound(self):
        self._seed_synthetic_jobs([
            {
                "id": f"prio-{index:03d}",
                "title": f"Backend Role {'Tie' if index < 250 else f'{index:03d}'}",
                "remote_type": "REMOTE",
                "score": 85 if index < 420 else 70,
            }
            for index in range(505)
        ])

        missing_profile = self.client.get("/jobs", params={"sort": "application_priority"})
        self.assertEqual(missing_profile.status_code, 422, missing_profile.text)

        small_page = self.client.get(
            "/jobs",
            params={"profile_id": PROFILE["id"], "sort": "application_priority", "limit": 5},
        )
        self.assertEqual(small_page.status_code, 200, small_page.text)
        small_body = small_page.json()
        self.assertEqual(len(small_body["jobs"]), 5)
        self.assertIs(small_body["has_more"], True)
        self.assertIsNotNone(small_body["next_cursor"])

        full_500 = self.client.get(
            "/jobs",
            params={"profile_id": PROFILE["id"], "sort": "application_priority", "limit": 500},
        )
        self.assertEqual(full_500.status_code, 200, full_500.text)
        full_body = full_500.json()
        expected_500_ids = [row["id"] for row in full_body["jobs"]]
        self.assertEqual(len(expected_500_ids), 500)
        self.assertIsNone(full_body["next_cursor"])
        self.assertIs(full_body["has_more"], False)

        # Compare 200/200/100 page union against limit=500 on 505 synthetic fixtures.
        page1 = self.client.get(
            "/jobs",
            params={"profile_id": PROFILE["id"], "sort": "application_priority", "limit": 200},
        )
        self.assertEqual(page1.status_code, 200, page1.text)
        body1 = page1.json()
        self.assertEqual(len(body1["jobs"]), 200)
        self.assertIs(body1["has_more"], True)
        self.assertIsNotNone(body1["next_cursor"])

        page2 = self.client.get(
            "/jobs",
            params={"profile_id": PROFILE["id"], "sort": "application_priority", "limit": 200, "cursor": body1["next_cursor"]},
        )
        self.assertEqual(page2.status_code, 200, page2.text)
        body2 = page2.json()
        self.assertEqual(len(body2["jobs"]), 200)
        self.assertIs(body2["has_more"], True)
        self.assertIsNotNone(body2["next_cursor"])

        page3 = self.client.get(
            "/jobs",
            params={"profile_id": PROFILE["id"], "sort": "application_priority", "limit": 200, "cursor": body2["next_cursor"]},
        )
        self.assertEqual(page3.status_code, 200, page3.text)
        body3 = page3.json()
        self.assertEqual(len(body3["jobs"]), 100)
        self.assertIs(body3["has_more"], False)
        self.assertIsNone(body3["next_cursor"])

        paged_ids = [row["id"] for row in body1["jobs"] + body2["jobs"] + body3["jobs"]]
        self.assertEqual(len(set(paged_ids)), 500)
        self.assertEqual(paged_ids, expected_500_ids)

        # Cursor >= 500 must fail closed instead of escaping the 500-candidate bound.
        scope = json.loads(base64.urlsafe_b64decode(body1["next_cursor"].encode("ascii")).decode("utf-8"))["scope"]
        past_500 = base64.urlsafe_b64encode(
            json.dumps({"v": 1, "scope": scope, "offset": 500}, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        self.assertEqual(
            self.client.get(
                "/jobs",
                params={"profile_id": PROFILE["id"], "sort": "application_priority", "limit": 200, "cursor": past_500},
            ).status_code,
            422,
        )


    def test_jobs_tied_continuation_bounds_notes_and_preserves_attribution(self):
        self._seed_synthetic_jobs([
            {"id": f"tied-job-{index}", "title": "Tied Role",
             "remote_type": "REMOTE", "score": 80}
            for index in range(5)
        ])
        timestamp = now()
        audit = []
        for index in range(5):
            audit.append({
                "id": f"tied-disposition-{index}",
                "entity_id": identity("job-tracking", PROFILE["id"], f"tied-job-{index}"),
                "action": "JOB_DISPOSITION",
                "payload": {"disposition": "SAVED", "sequence": 1},
                "timestamp": timestamp,
            })
        entity_zero = identity("job-tracking", PROFILE["id"], "tied-job-0")
        for index in range(620):
            audit.append({
                "id": f"tied-note-{index:04d}", "entity_id": entity_zero,
                "action": "JOB_NOTE",
                "payload": {"note_id": f"tied-note-{index:04d}",
                            "text": "Synthetic note", "sequence": index + 2},
                "timestamp": timestamp,
            })
        with self.store.engine.begin() as connection:
            connection.execute(insert(m.audit), audit)
        statements = []

        def capture(_connection, _cursor, statement, parameters, _context, _many):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append((statement, parameters))

        event.listen(self.store.engine, "before_cursor_execute", capture)
        stopped = [False]

        def stop_capture():
            if not stopped[0]:
                event.remove(self.store.engine, "before_cursor_execute", capture)
                stopped[0] = True

        self.addCleanup(stop_capture)
        cursor = None
        seen = []
        while True:
            params = {"profile_id": PROFILE["id"], "sort": "score", "limit": 2}
            if cursor is not None:
                params["cursor"] = cursor
            response = self.client.get("/jobs", params=params)
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            for row in body["jobs"]:
                self.assertEqual(row["tracking"]["disposition"], "SAVED")
                self.assertEqual(row["posting_sources"], ["synthetic-pagination"])
                seen.append(row["id"])
            if not body["has_more"]:
                self.assertIsNone(body["next_cursor"])
                break
            self.assertIsNotNone(body["next_cursor"])
            cursor = body["next_cursor"]
        self.assertEqual(seen, [f"tied-job-{index}" for index in range(5)])
        stop_capture()
        with self.store.engine.connect() as connection:
            bounded = []
            for statement, parameters in statements:
                params = tuple(parameters) if not isinstance(parameters, dict) else parameters
                returned = connection.exec_driver_sql(
                    f"SELECT COUNT(*) FROM ({statement}) AS measured", params
                ).scalar_one()
                bounded.append((statement, returned))
        audit_queries = [
            (statement, returned) for statement, returned in bounded
            if "audit_events" in statement.lower()
        ]
        self.assertTrue(audit_queries)
        self.assertLessEqual(max(returned for _, returned in audit_queries), 500)

    def test_jobs_page_bounds_posting_aggregation_at_requirement_scale(self):
        # Exercise the stated data scale with synthetic local records: 100k
        # historical postings, 10k canonical jobs, and 1k applications.
        canonical_count = 10_000
        postings_per_job = 10
        application_count = 1_000
        timestamp = now()
        profile_version = self.store.profile(PROFILE["id"])["version"]

        with self.store.engine.begin() as connection:
            connection.execute(insert(m.companies), [{
                "id": "scale-company", "name": "Synthetic Scale Co",
                "domain": "scale.example.test", "parent_company_id": None,
                "relationship_type": None,
            }])
            for start in range(0, canonical_count, 1_000):
                end = min(start + 1_000, canonical_count)
                jobs = [{
                    "id": f"scale-job-{index:05d}", "company_id": "scale-company",
                    "requisition": f"scale-role-{index:05d}",
                    "title": f"Scale role {index:05d}",
                    "description": "Synthetic scale fixture", "skills": [],
                    "location": "Remote", "remote_type": "REMOTE", "attributes": {},
                } for index in range(start, end)]
                routes = [{
                    "id": f"scale-route-{index:05d}",
                    "job_id": f"scale-job-{index:05d}", "company_id": "scale-company",
                    "provider": "fixture", "tenant": "scale",
                    "requisition": f"scale-role-{index:05d}",
                    "url": "https://scale.example.test/apply",
                } for index in range(start, end)]
                connection.execute(insert(m.jobs), jobs)
                connection.execute(insert(m.routes), routes)

            for start in range(0, canonical_count, 500):
                end = min(start + 500, canonical_count)
                postings = [{
                    "id": f"scale-posting-{index:06d}",
                    "job_id": f"scale-job-{index // postings_per_job:05d}",
                    "source": "synthetic-scale", "source_job_id": f"posting-{index:06d}",
                    "source_url": "https://scale.example.test/jobs/role",
                    "application_url": "https://scale.example.test/apply",
                    "raw": {}, "fetched_at": timestamp,
                } for index in range(start * postings_per_job, end * postings_per_job)]
                connection.execute(insert(m.postings), postings)

            applications = [{
                "id": f"scale-application-{index:05d}",
                "job_id": f"scale-job-{index:05d}",
                "route_id": f"scale-route-{index:05d}", "profile_id": PROFILE["id"],
                "profile_version": profile_version, "state": "PREPARED", "target": "LOCAL",
                "fact_ids": [], "trace": {}, "document_version": 1, "confirmation": None,
                "created_at": timestamp, "submitted_at": None,
            } for index in range(application_count)]
            connection.execute(insert(m.applications), applications)

            self.assertEqual(
                connection.execute(select(func.count()).select_from(m.jobs).where(
                    m.jobs.c.id.like("scale-job-%"))).scalar_one(), canonical_count)
            self.assertEqual(
                connection.execute(select(func.count()).select_from(m.postings).where(
                    m.postings.c.id.like("scale-posting-%"))).scalar_one(),
                canonical_count * postings_per_job)
            self.assertEqual(
                connection.execute(select(func.count()).select_from(m.applications).where(
                    m.applications.c.id.like("scale-application-%"))).scalar_one(), application_count)

        posting_queries = []

        def record_posting_query(_connection, _cursor, statement, parameters, _context, _many):
            if "FROM job_postings" in statement:
                posting_queries.append((statement, parameters))

        event.listen(self.store.engine, "after_cursor_execute", record_posting_query)
        self.addCleanup(event.remove, self.store.engine, "after_cursor_execute", record_posting_query)
        page = self.store.jobs(profile_id=PROFILE["id"], sort="title", limit=25)

        self.assertEqual(len(page), 25)
        self.assertEqual([row["posting_count"] for row in page], [postings_per_job] * 25)
        self.assertTrue(all(row["application_id"] for row in page))
        self.assertEqual(len(posting_queries), 1)
        query, parameters = posting_queries[0]
        self.assertIn("job_postings.job_id IN", query)
        self.assertEqual(len(parameters), 25)


if __name__ == "__main__":
    unittest.main()
