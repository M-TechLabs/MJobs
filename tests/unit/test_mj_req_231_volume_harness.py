"""Unit tests for the bounded MJ-REQ-231 synthetic volume harness guards."""
from contextlib import redirect_stdout
import io
import json
import os
from unittest import mock
import unittest

from tools.verification import mj_req_231_volume_harness as harness


class MjReq231VolumeHarnessTests(unittest.TestCase):
    def test_higher_profile_advances_beyond_existing_scale_snapshots(self):
        profile = harness.validate_profile("higher")
        self.assertGreater(profile.postings, 100_000)
        self.assertGreater(profile.jobs, 10_000)
        self.assertGreater(profile.applications, 2_000)
        self.assertGreater(profile.sources, 2_000)
        self.assertGreater(profile.sources, 3_000)
        self.assertGreaterEqual(profile.postings, 200_000)
        self.assertGreaterEqual(profile.jobs, 20_000)
        self.assertEqual(profile.sources % profile.companies, 0)
        self.assertGreater(profile.sources // profile.companies, 1)
        self.assertGreaterEqual(profile.browser_cycles, 2)

    def test_smoke_profile_is_bounded_and_exercises_two_pages(self):
        profile = harness.validate_profile("smoke")
        total_rows = (
            profile.companies
            + profile.sources
            + profile.jobs
            + profile.postings
            + profile.applications
        )
        self.assertLess(total_rows, 2_000)
        self.assertGreater(profile.sources, harness.PAGE_SIZE * 2)
        self.assertGreater(profile.jobs, harness.PAGE_SIZE * 2)
        self.assertGreater(profile.applications, harness.PAGE_SIZE * 2)
        self.assertEqual(profile.browser_cycles, 1)
        with self.assertRaises(ValueError):
            harness.validate_profile("missing")

    def test_preflight_requires_opt_in_slot_memory_and_browser_build(self):
        memory = 12 * 1024 * 1024 * 1024
        refused = harness.evaluate_preflight(
            "higher",
            {},
            free_memory_bytes=memory,
            web_dist_present=True,
            phase="api",
        )
        self.assertFalse(refused["allowed"])
        self.assertEqual(refused["status"], "NOT_RUN")
        self.assertTrue(any(harness.OPT_IN_ENV in reason for reason in refused["reasons"]))
        self.assertTrue(any(harness.SLOT_ENV in reason for reason in refused["reasons"]))

        opted_in = {harness.OPT_IN_ENV: "1"}
        no_slot = harness.evaluate_preflight(
            "higher",
            opted_in,
            free_memory_bytes=memory,
            web_dist_present=True,
            phase="api",
        )
        self.assertFalse(no_slot["allowed"])
        self.assertTrue(any(harness.SLOT_ENV in reason for reason in no_slot["reasons"]))

        low_memory = harness.evaluate_preflight(
            "higher",
            {**opted_in, harness.SLOT_ENV: "slot-1"},
            free_memory_bytes=harness.MIN_FREE_MEMORY_BYTES - 1,
            web_dist_present=True,
            phase="api",
        )
        self.assertFalse(low_memory["allowed"])
        self.assertTrue(any("memory" in reason for reason in low_memory["reasons"]))

        no_build = harness.evaluate_preflight(
            "higher",
            {**opted_in, harness.SLOT_ENV: "slot-1"},
            free_memory_bytes=memory,
            web_dist_present=False,
            phase="browser",
        )
        self.assertFalse(no_build["allowed"])
        self.assertTrue(any("apps/web" in reason for reason in no_build["reasons"]))

        ready = harness.evaluate_preflight(
            "higher",
            {**opted_in, harness.SLOT_ENV: "slot-1"},
            free_memory_bytes=memory,
            web_dist_present=True,
            phase="both",
        )
        self.assertTrue(ready["allowed"])
        self.assertEqual(ready["status"], "READY")
        self.assertTrue(ready["slot_present"])
        self.assertEqual(ready["required_free_memory_bytes"], harness.MIN_FREE_MEMORY_BYTES)

    def test_smoke_profile_needs_opt_in_but_no_coordinated_slot(self):
        refused = harness.evaluate_preflight(
            "smoke",
            {},
            free_memory_bytes=2 * 1024 * 1024 * 1024,
            web_dist_present=True,
            phase="api",
        )
        self.assertFalse(refused["allowed"])
        self.assertTrue(any(harness.OPT_IN_ENV in reason for reason in refused["reasons"]))
        self.assertFalse(any(harness.SLOT_ENV in reason for reason in refused["reasons"]))

        ready = harness.evaluate_preflight(
            "smoke",
            {harness.OPT_IN_ENV: "1"},
            free_memory_bytes=2 * 1024 * 1024 * 1024,
            web_dist_present=True,
            phase="api",
        )
        self.assertTrue(ready["allowed"])
        self.assertFalse(ready["slot_present"])

    def test_preflight_reports_database_and_rejects_invalid_postgres_url(self):
        memory = 12 * 1024 * 1024 * 1024
        sqlite = harness.evaluate_preflight(
            "smoke",
            {harness.OPT_IN_ENV: "1"},
            free_memory_bytes=memory,
            web_dist_present=True,
            phase="api",
        )
        self.assertEqual(sqlite["database"], "sqlite")

        postgres = harness.evaluate_preflight(
            "smoke",
            {
                harness.OPT_IN_ENV: "1",
                harness.POSTGRES_URL_ENV: "postgresql://mjobs_test_user:pw@127.0.0.1:5432/mjobs_test",
            },
            free_memory_bytes=memory,
            web_dist_present=True,
            phase="api",
        )
        self.assertTrue(postgres["allowed"])
        self.assertEqual(postgres["database"], "postgresql")
        self.assertNotIn("pw", json.dumps(postgres))

        for invalid in (
            "postgresql://remote.example/mjobs_test",
            "postgresql://localhost/production",
            "postgresql://localhost/mjobs_test?host=remote.example",
            "sqlite:///local.db",
        ):
            with self.subTest(invalid=invalid):
                refused = harness.evaluate_preflight(
                    "smoke",
                    {
                        harness.OPT_IN_ENV: "1",
                        harness.POSTGRES_URL_ENV: invalid,
                    },
                    free_memory_bytes=memory,
                    web_dist_present=True,
                    phase="api",
                )
                self.assertFalse(refused["allowed"])
                self.assertTrue(any("loopback" in reason for reason in refused["reasons"]))

    def test_disposable_postgres_url_accepts_only_loopback_test_databases(self):
        for value in (
            "postgresql://mjobs_test_user:pw@localhost/mjobs_test",
            "postgresql+psycopg://user:pw@127.0.0.1:5433/mjobs_test_volume",
            "postgresql://localhost/mjobs_test",
        ):
            with self.subTest(value=value):
                self.assertTrue(harness.disposable_postgres_url(value).database.startswith("mjobs_test"))
        for value in (
            "",
            "sqlite:///local.db",
            "postgresql://localhost/mjobs",
            "postgresql://remote.example/mjobs_test",
            "postgresql://localhost/mjobs_test?service=production",
            "not a url",
        ):
            with self.subTest(value=value), self.assertRaisesRegex(
                ValueError, "loopback disposable mjobs_test"
            ):
                harness.disposable_postgres_url(value)

    def test_heap_spread_assertion_rejects_growth_and_matches_forced_control(self):
        self.assertEqual(harness.retained_heap_spread([100, 104, 102]), 4)
        self.assertEqual(
            harness.assert_retained_heap_spread([100, 104, 102], label="stable", limit=8),
            4,
        )
        with self.assertRaises(ValueError):
            harness.retained_heap_spread([100])
        with self.assertRaises(ValueError):
            harness.retained_heap_spread([100, 0])
        with self.assertRaisesRegex(
            AssertionError, "retained JS heap spread was 32 bytes, above the 8-byte bound"
        ):
            harness.assert_retained_heap_spread([100, 132], label="growing", limit=8)
        forced_growth = 32 * 1024 * 1024
        with self.assertRaisesRegex(
            AssertionError, "forced allocation retained JS heap spread"
        ):
            harness.assert_retained_heap_spread(
                [20_000_000, 20_000_000 + forced_growth],
                label="forced allocation",
            )

    def test_pagination_helpers_reject_oversized_repeated_and_overlapping_pages(self):
        payload = {
            "jobs": [{"id": "job-1"}, {"id": "job-2"}],
            "total_count": 5,
            "has_more": True,
            "next_cursor": "cursor-2",
        }
        self.assertEqual(
            harness.page_row_ids(
                "jobs",
                payload,
                rows_key="jobs",
                limit=2,
                expected_total=5,
                require_more=True,
            ),
            ["job-1", "job-2"],
        )
        with self.assertRaisesRegex(AssertionError, "above the 1-row page bound"):
            harness.page_row_ids("jobs", payload, rows_key="jobs", limit=1)
        with self.assertRaisesRegex(AssertionError, "total_count"):
            harness.page_row_ids(
                "jobs", payload, rows_key="jobs", limit=2, expected_total=6
            )
        with self.assertRaisesRegex(AssertionError, "next_cursor"):
            harness.page_row_ids(
                "jobs",
                {**payload, "next_cursor": None},
                rows_key="jobs",
                limit=2,
                require_more=True,
            )
        with self.assertRaisesRegex(AssertionError, "repeated a row id"):
            harness.page_row_ids(
                "jobs",
                {**payload, "jobs": [{"id": "job-1"}, {"id": "job-1"}]},
                rows_key="jobs",
                limit=2,
            )
        harness.assert_disjoint_pages("jobs", ["job-1"], ["job-2"])
        with self.assertRaisesRegex(AssertionError, "overlapped"):
            harness.assert_disjoint_pages("jobs", ["job-1", "job-2"], ["job-2"])

    def test_company_source_sql_bounds_validate_exact_limits(self):
        measured = [
            (
                "SELECT row_number() over (...) FROM audit_events LIMIT :x",
                {"history_limit": harness.PAGE_SIZE * harness.HISTORY_CAP},
                harness.PAGE_SIZE * harness.HISTORY_CAP,
            ),
            (
                "SELECT row_number() over (...) FROM source_quality_observations LIMIT :y",
                {"availability_limit": harness.PAGE_SIZE},
                harness.PAGE_SIZE,
            ),
            (
                "SELECT id FROM company_job_sources LIMIT :z",
                {"page_limit": harness.PAGE_SIZE},
                harness.PAGE_SIZE,
            ),
        ]
        bounds = harness.assert_company_source_sql_bounds(
            measured,
            limit=harness.PAGE_SIZE,
            expect_history_rows=harness.PAGE_SIZE * harness.HISTORY_CAP,
            expect_availability_rows=harness.PAGE_SIZE,
        )
        self.assertEqual(bounds["history_limit"], 800)
        self.assertEqual(bounds["availability_limit"], 40)
        self.assertEqual(bounds["max_other_rows"], 40)
        with self.assertRaisesRegex(AssertionError, "history query is missing SQL LIMIT"):
            harness.assert_company_source_sql_bounds(
                [
                    (
                        "SELECT row_number() over (...) FROM audit_events",
                        {"history_limit": 800},
                        800,
                    ),
                    measured[1],
                ],
                limit=harness.PAGE_SIZE,
            )
        with self.assertRaisesRegex(AssertionError, "non-history query returning 41 rows"):
            harness.assert_company_source_sql_bounds(
                [measured[0], measured[1], (measured[2][0], measured[2][1], 41)],
                limit=harness.PAGE_SIZE,
            )

    def test_deterministic_seeded_page_id_helpers(self):
        self.assertEqual(
            harness.expected_job_ids(3),
            ["scale-job-000000", "scale-job-000001", "scale-job-000002"],
        )
        self.assertEqual(
            harness.expected_company_source_ids(3),
            ["scale-source-00000", "scale-source-00001", "scale-source-00002"],
        )
        self.assertEqual(
            harness.expected_application_history_ids(5),
            [
                "scale-app-00004",
                "scale-app-00003",
                "scale-app-00002",
                "scale-app-00001",
                "scale-app-00000",
            ],
        )
        self.assertEqual(
            harness.expected_application_history_ids(7),
            [f"scale-app-{index:05d}" for index in range(6, -1, -1)],
        )

    def test_sqlite_plan_classification_detects_scan_and_index(self):
        scan = harness.classify_sqlite_plan_lines(
            ["(8, 5, 128, 'SCAN audit_events')"]
        )
        self.assertEqual(scan, {"scans_audit_events": True, "uses_audit_index": False})
        search = harness.classify_sqlite_plan_lines([
            "(9, 5, 136, 'SEARCH audit_events USING INDEX "
            "ix_audit_events_action_entity_timestamp (action=? AND entity_id=?)')"
        ])
        self.assertEqual(search, {"scans_audit_events": False, "uses_audit_index": True})
        self.assertEqual(
            harness.classify_sqlite_plan_lines(["SCAN audit_events", "USE TEMP B-TREE"]),
            {"scans_audit_events": True, "uses_audit_index": False},
        )

    def test_postgres_plan_classification_detects_seq_scan_and_index(self):
        seq_scan = harness.classify_postgres_plan_lines([
            "Seq Scan on audit_events  (cost=0.00..12.00 rows=1 width=32)",
        ])
        self.assertEqual(seq_scan, {"scans_audit_events": True, "uses_audit_index": False})
        parallel_scan = harness.classify_postgres_plan_lines([
            "Parallel Seq Scan on audit_events  (cost=0.00..12.00 rows=1 width=32)",
        ])
        self.assertTrue(parallel_scan["scans_audit_events"])
        indexed = harness.classify_postgres_plan_lines([
            "Limit  (cost=0.00..12.00 rows=40 width=32)",
            "  ->  Bitmap Heap Scan on audit_events  (cost=4.00..12.00 rows=40 width=32)",
            "        ->  Bitmap Index Scan on ix_audit_events_action_entity_timestamp  (cost=0.00..4.00 rows=40 width=0)",
        ])
        self.assertEqual(indexed, {"scans_audit_events": False, "uses_audit_index": True})

    def test_sqlite_audit_query_plans_capture_scan_and_index_observations(self):
        from sqlalchemy import create_engine

        engine = create_engine("sqlite://")
        try:
            with engine.begin() as connection:
                connection.exec_driver_sql(
                    "CREATE TABLE audit_events (id TEXT PRIMARY KEY, entity_id TEXT, "
                    "action TEXT, payload TEXT, timestamp TEXT)"
                )
                connection.exec_driver_sql(
                    "CREATE INDEX ix_audit_events_action_entity_timestamp "
                    "ON audit_events (action, entity_id, timestamp)"
                )
                connection.exec_driver_sql(
                    "INSERT INTO audit_events VALUES ('1', 'entity-1', 'ACTION', '{}', 't1')"
                )

            class FakeStore:
                pass

            store = FakeStore()
            store.engine = engine
            measured = [
                (
                    "SELECT row_number() over () AS rank FROM audit_events "
                    "WHERE action = ? AND entity_id = ?",
                    ("ACTION", "entity-1"),
                    1,
                ),
                (
                    "SELECT DISTINCT payload FROM audit_events WHERE payload = ?",
                    ("{}",),
                    1,
                ),
                ("SELECT id FROM another_table", (), 0),
            ]
            plans = harness.sqlite_audit_query_plans(store, measured)
        finally:
            engine.dispose()
        self.assertEqual(
            [plan["kind"] for plan in plans],
            ["company_source_history", "profile_company_association"],
        )
        by_kind = {plan["kind"]: plan for plan in plans}
        self.assertTrue(by_kind["company_source_history"]["uses_audit_index"])
        self.assertFalse(by_kind["company_source_history"]["scans_audit_events"])
        self.assertTrue(by_kind["profile_company_association"]["scans_audit_events"])
        self.assertTrue(by_kind["company_source_history"]["plan"])

    def test_audit_query_plan_assertion_requires_index_for_both_queries(self):
        good = [
            {
                "kind": "company_source_history",
                "uses_audit_index": True,
                "scans_audit_events": False,
                "plan": ["SEARCH audit_events USING INDEX ix_audit_events_action_entity_timestamp"],
            },
            {
                "kind": "profile_company_association",
                "uses_audit_index": True,
                "scans_audit_events": False,
                "plan": ["SEARCH audit_events USING INDEX ix_audit_events_action_entity_timestamp"],
            },
        ]
        harness.assert_audit_query_plans(good)
        with self.assertRaisesRegex(AssertionError, "company_source_history audit query did not use"):
            harness.assert_audit_query_plans([
                {**good[0], "uses_audit_index": False, "scans_audit_events": True},
                good[1],
            ])
        with self.assertRaisesRegex(AssertionError, "Expected company-source history"):
            harness.assert_audit_query_plans([good[1]])

    def test_cli_refuses_without_opt_in_before_any_seeding(self):
        env = {
            harness.OPT_IN_ENV: "0",
            harness.PROFILE_ENV: "higher",
            harness.SLOT_ENV: "",
        }
        output = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
            harness, "available_host_memory_bytes", return_value=8 * 1024 * 1024 * 1024
        ), mock.patch.object(
            harness,
            "prepared_volume_store",
            side_effect=AssertionError("heavy seeding must not start"),
        ), redirect_stdout(output):
            exit_code = harness.main(["--profile", "higher", "--phase", "api"])
        self.assertEqual(exit_code, 2)
        rendered = output.getvalue().strip()
        self.assertTrue(rendered.startswith(harness.RESULT_PREFIX))
        result = json.loads(rendered[len(harness.RESULT_PREFIX):])
        self.assertEqual(result["status"], "NOT_RUN")
        self.assertFalse(result["preflight"]["allowed"])
        self.assertTrue(
            any(harness.OPT_IN_ENV in reason for reason in result["preflight"]["reasons"])
        )


if __name__ == "__main__":
    unittest.main()
