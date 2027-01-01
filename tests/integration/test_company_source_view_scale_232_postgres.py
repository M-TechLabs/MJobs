"""MJ-REQ-231: bounded company-source page work on disposable PostgreSQL.

Runs whenever MJOBS_TEST_POSTGRES_URL points at a disposable loopback
PostgreSQL database, including the hosted PostgreSQL integration lane. Locally,
run it through ``python -m tools.dev_fixture_guard run --profile postgres -- ...``.
This is deliberately a modest single-process fixture (400 companies, 2,000
sources, about 58,000 audit rows), not a benchmark and not the full
hundreds-of-thousands target. Elapsed times are printed as observations only.
"""
import copy
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import random
import tempfile
import time
import unittest
from collections.abc import Mapping
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text

from apps.api.main import COMPANY_SOURCE_LEGACY_PAGE_SIZE, create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from tests.integration.test_company_source_view_scale_232 import (
    AVAILABILITY_RULES, HISTORY_CAP, PAGE_SIZE, _company_id, _event_id,
    _is_history, _is_latest_availability, _source_id, _timestamp,
)
from tests.integration.test_lever_form_review_flow import _disposable_postgres_url
from tests.integration.test_spine import PROFILE

POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")
COMPANIES = 400
SOURCES_PER_COMPANY = 5
TOTAL_SOURCES = COMPANIES * SOURCES_PER_COMPANY
FIRST_PAGE_COMPANIES = range(8)
EVENTS_PER_SOURCE = 25
ENROLLMENTS_PER_COMPANY = 8
SCALE_COMPANIES = 100
SCALE_SOURCES = SCALE_COMPANIES
SCALE_JOBS = 10_000
SCALE_POSTINGS = 100_000
SCALE_APPLICATIONS = 2_000
SCALE_PAGE_SIZE = 40


def _is_profile_company(statement):
    lower = statement.lower()
    return (
        "from audit_events" in lower
        and "distinct" in lower
        and "row_number() over" not in lower
    )


def _seed(store, company_numbers):
    companies, rows, audit, observations = [], [], [], []
    for company in company_numbers:
        company_id = _company_id(company)
        companies.append({"id": company_id, "name": f"Company {company:04d}",
                          "domain": f"{company_id}.example"})
        for index in range(ENROLLMENTS_PER_COMPANY):
            for profile_id in ("fixture", "other-profile"):
                audit.append({
                    "id": f"enrolled-{profile_id}-{company_id}-{index:02d}", "entity_id": profile_id,
                    "action": "COMPANY_DISCOVERED", "timestamp": _timestamp(index % 25),
                    "payload": {"company_id": company_id},
                })
        for slot in range(SOURCES_PER_COMPANY):
            source_id = _source_id(company, slot)
            endpoint = f"https://{company_id}.example/{slot}/jobs.xml"
            rows.append({
                "id": source_id, "company_id": company_id, "provider": "rss",
                "tenant": f"{company_id}-{slot}", "endpoint": endpoint, "feed_url": endpoint,
                "career_url": f"https://{company_id}.example/{slot}", "collection_strategy": "RSS",
                "discovered_automatically": True, "confidence": 0.88,
            })
            for index in range(EVENTS_PER_SOURCE):
                audit.append({
                    "id": _event_id(source_id, index), "entity_id": company_id,
                    "action": "COMPANY_SOURCE_REFRESHED", "timestamp": _timestamp(index),
                    "payload": {"company_source_id": source_id},
                })
            audit.append({
                "id": f"ignored-{source_id}", "entity_id": company_id, "action": "UNRELATED_ACTION",
                "timestamp": "2026-12-01T00:00:00+00:00", "payload": {"company_source_id": source_id},
            })
            for order, (hour, available, current) in enumerate(AVAILABILITY_RULES[slot][0]):
                observations.append({
                    "id": f"observation-{source_id}-{order}", "company_source_id": source_id,
                    "source_endpoint": endpoint if current else endpoint + ".superseded",
                    "observed_at": f"2026-12-01T{hour:02d}:00:00+00:00",
                    "succeeded": True, "available": available,
                })
    random.Random(232).shuffle(audit)
    random.Random(232).shuffle(observations)
    with store.engine.begin() as connection:
        connection.execute(m.companies.insert(), companies)
        connection.execute(m.company_sources.insert(), rows)
        connection.execute(m.audit.insert(), audit)
        connection.execute(m.source_quality_observations.insert(), observations)


@unittest.skipUnless(POSTGRES_URL, "Set MJOBS_TEST_POSTGRES_URL to a disposable loopback mjobs_test database")
class CompanySourceViewScalePostgreSQLTests(unittest.TestCase):
    def setUp(self):
        url = _disposable_postgres_url(POSTGRES_URL)
        self.schema = "mjobs_scale_232_" + uuid4().hex
        self.admin = create_engine(url)
        self.addCleanup(self._drop_schema)
        with self.admin.begin() as connection:
            connection.execute(text('CREATE SCHEMA "' + self.schema + '"'))
        scoped = url.update_query_dict({
            "options": "-csearch_path=" + self.schema + " -cstatement_timeout=120000",
        })
        self.database_url = scoped.render_as_string(hide_password=False)
        root = Path(__file__).resolve().parents[2]
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        config.set_main_option("sqlalchemy.url", self.database_url.replace("%", "%%"))
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.database_url}):
            command.upgrade(config, "head")
        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        other = copy.deepcopy(PROFILE)
        other["id"], other["email"] = "other-profile", "other@example.invalid"
        self.store.save_profile(other)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:8090", Path(self.temp.name), operation_mode="FIXTURE"))

    def _drop_schema(self):
        try:
            with self.admin.begin() as connection:
                connection.execute(text('DROP SCHEMA IF EXISTS "' + self.schema + '" CASCADE'))
        finally:
            self.admin.dispose()

    def _analyze(self):
        with self.store.engine.begin() as connection:
            for table in (
                m.companies, m.company_sources, m.audit, m.source_quality_observations,
            ):
                connection.exec_driver_sql("ANALYZE " + table.name)

    def _measure(self, call, *, replay_limit=None):
        statements = []

        def capture(_conn, _cursor, statement, parameters, _context, _executemany):
            if statement.lstrip().upper().startswith(("SELECT", "WITH")):
                statements.append((statement, parameters))

        event.listen(self.store.engine, "before_cursor_execute", capture)
        try:
            started = time.perf_counter()
            result = call()
            elapsed = time.perf_counter() - started
        finally:
            event.remove(self.store.engine, "before_cursor_execute", capture)
        measured = []
        with self.store.engine.begin() as connection:
            # Bound replay work inside the small disposable container: keep
            # captured-statement checks out of parallel workers, lower work_mem,
            # and optionally fetch only a bounded number of replay rows instead
            # of wrapping every statement in an unbounded COUNT(*).
            connection.exec_driver_sql("SET LOCAL work_mem = '4MB'")
            connection.exec_driver_sql("SET LOCAL max_parallel_workers_per_gather = 0")
            connection.exec_driver_sql("SET LOCAL jit = off")
            for statement, parameters in statements:
                params = parameters if isinstance(parameters, Mapping) else tuple(parameters)
                if replay_limit is None:
                    returned = connection.exec_driver_sql(
                        f"SELECT COUNT(*) FROM ({statement}) AS measured", params).scalar_one()
                else:
                    rows = connection.exec_driver_sql(
                        f"SELECT 1 FROM ({statement}) AS measured LIMIT {int(replay_limit)}",
                        params,
                    ).fetchall()
                    returned = len(rows)
                measured.append((statement, parameters, returned))
        return result, measured, elapsed

    def _get_first_page(self):
        return self.client.get(
            "/company-sources/view", params={"profile_id": "fixture", "limit": PAGE_SIZE})

    def _timed_first_page(self):
        started = time.perf_counter()
        response = self._get_first_page()
        elapsed = time.perf_counter() - started
        self.assertEqual(response.status_code, 200)
        return response.json(), elapsed

    def _assert_row_and_query_limits(self, measured):
        def values(parameters):
            return list(parameters.values()) if isinstance(parameters, Mapping) else list(parameters)

        history = [item for item in measured if _is_history(item[0])]
        availability = [item for item in measured if _is_latest_availability(item[0])]
        self.assertEqual(len(history), 1)
        self.assertEqual(len(availability), 1)
        self.assertIn("LIMIT", history[0][0].upper())
        self.assertIn(PAGE_SIZE * HISTORY_CAP, values(history[0][1]))
        self.assertEqual(history[0][2], PAGE_SIZE * HISTORY_CAP)
        self.assertIn("LIMIT", availability[0][0].upper())
        self.assertIn(PAGE_SIZE, values(availability[0][1]))
        self.assertLessEqual(availability[0][2], PAGE_SIZE)
        for statement, _parameters, returned in measured:
            if not _is_history(statement):
                self.assertLessEqual(returned, PAGE_SIZE, statement)

    def _plan(self, statement, parameters):
        params = parameters if isinstance(parameters, Mapping) else tuple(parameters)
        with self.store.engine.connect() as connection:
            rows = connection.exec_driver_sql("EXPLAIN " + statement, params).fetchall()
        return "\n".join(str(row[0]) for row in rows)

    def test_bounded_page_work_and_audit_index_on_postgresql(self):
        _seed(self.store, FIRST_PAGE_COMPANIES)
        self._analyze()
        self.assertEqual(self.client.get(
            "/company-sources/view", params={"profile_id": "fixture", "limit": PAGE_SIZE}
        ).status_code, 200)  # warm connection and prepared statements
        small_response, small_measured, small_first = self._measure(self._get_first_page)
        self.assertEqual(small_response.status_code, 200)
        small_body = small_response.json()
        small_times = [small_first] + [self._timed_first_page()[1] for _ in range(2)]

        _seed(self.store, range(len(FIRST_PAGE_COMPANIES), COMPANIES))
        self._analyze()
        large_response, large_measured, large_first = self._measure(self._get_first_page)
        self.assertEqual(large_response.status_code, 200)
        large_body = large_response.json()
        large_times = [large_first] + [self._timed_first_page()[1] for _ in range(2)]

        self.assertEqual(small_body["total_count"], len(FIRST_PAGE_COMPANIES) * SOURCES_PER_COMPANY)
        self.assertEqual(large_body["total_count"], TOTAL_SOURCES)
        self.assertEqual(len(large_body["company_sources"]), PAGE_SIZE)
        small_rows, large_rows = (
            [{key: value for key, value in row.items() if key != "quality"} for row in body["company_sources"]]
            for body in (small_body, large_body)
        )
        self.assertEqual(large_rows, small_rows)
        self._assert_row_and_query_limits(small_measured)
        self._assert_row_and_query_limits(large_measured)

        history_statement, history_parameters = next(
            (statement, parameters) for statement, parameters, _rows in large_measured
            if _is_history(statement))
        history_plan = self._plan(history_statement, history_parameters)
        self.assertIn("ix_audit_events_action_entity_timestamp", history_plan)
        self.assertNotIn("Seq Scan on audit_events", history_plan)

        profile_company_queries = [
            (statement, parameters, rows) for statement, parameters, rows in large_measured
            if _is_profile_company(statement)
        ]
        profile_company_plan = None
        if profile_company_queries:
            pc_statement, pc_parameters, pc_rows = profile_company_queries[0]
            self.assertLessEqual(pc_rows, PAGE_SIZE)
            profile_company_plan = self._plan(pc_statement, pc_parameters).splitlines()

        statuses = {row["id"]: row["status"] for row in large_body["company_sources"]}
        for company in range(PAGE_SIZE // SOURCES_PER_COMPANY):
            for slot, (_observations, expected) in enumerate(AVAILABILITY_RULES[:SOURCES_PER_COMPANY]):
                self.assertEqual(statuses[_source_id(company, slot)], expected)

        legacy = self.client.get("/company-sources/view", params={"profile_id": "fixture"})
        self.assertEqual(legacy.status_code, 200)
        legacy_body = legacy.json()
        self.assertEqual(legacy_body["total_count"], TOTAL_SOURCES)
        self.assertEqual(legacy_body["limit"], COMPANY_SOURCE_LEGACY_PAGE_SIZE)
        self.assertEqual(len(legacy_body["company_sources"]), COMPANY_SOURCE_LEGACY_PAGE_SIZE)
        self.assertTrue(legacy_body["has_more"])
        self.assertIsInstance(legacy_body["next_cursor"], str)

        print("MJREQ231_POSTGRES_RESULT " + repr({
            "sources": TOTAL_SOURCES,
            "companies": COMPANIES,
            "audit_rows_approx": COMPANIES * (
                ENROLLMENTS_PER_COMPANY * 2 + SOURCES_PER_COMPANY * (EVENTS_PER_SOURCE + 1)),
            "page_size": PAGE_SIZE,
            "small_samples_s": [round(value, 4) for value in small_times],
            "large_samples_s": [round(value, 4) for value in large_times],
            "small_median_s": round(sorted(small_times)[1], 4),
            "large_median_s": round(sorted(large_times)[1], 4),
            "history_plan": history_plan.splitlines(),
            "profile_company_plan": profile_company_plan,
        }))

    def test_stated_scale_volumes_paginate_bounded_on_postgresql(self):
        profile_version = self.store.profile("fixture")["version"]
        seed_started = time.perf_counter()
        with self.store.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO companies (id, name, domain) "
                    "SELECT 'scale-co-' || lpad(g::text, 4, '0'), "
                    "       'Scale Employer ' || lpad(g::text, 4, '0'), "
                    "       'scale-' || g::text || '.example.invalid' "
                    "FROM generate_series(0, :companies_last) AS g"
                ),
                {"companies_last": SCALE_COMPANIES - 1},
            )
            connection.execute(
                text(
                    "INSERT INTO canonical_jobs "
                    "(id, company_id, requisition, title, description, skills, location, remote_type, attributes) "
                    "SELECT 'scale-job-' || lpad(g::text, 6, '0'), "
                    "       'scale-co-' || lpad((g % :companies)::text, 4, '0'), "
                    "       'scale-req-' || lpad(g::text, 6, '0'), "
                    "       'Synthetic Scale Role ' || lpad(g::text, 6, '0'), "
                    "       'Synthetic fixture posting for MJ-REQ-231 scale check.', "
                    "       '[]'::json, 'Remote', 'REMOTE', '{}'::json "
                    "FROM generate_series(0, :jobs_last) AS g"
                ),
                {"companies": SCALE_COMPANIES, "jobs_last": SCALE_JOBS - 1},
            )
            connection.execute(
                text(
                    "INSERT INTO application_routes "
                    "(id, job_id, company_id, provider, tenant, requisition, url) "
                    "SELECT 'scale-route-' || lpad(g::text, 6, '0'), "
                    "       'scale-job-' || lpad(g::text, 6, '0'), "
                    "       'scale-co-' || lpad((g % :companies)::text, 4, '0'), "
                    "       'fixture', 'scale-fixture', "
                    "       'scale-req-' || lpad(g::text, 6, '0'), "
                    "       'http://127.0.0.1:1/apply/' || g::text "
                    "FROM generate_series(0, :jobs_last) AS g"
                ),
                {"companies": SCALE_COMPANIES, "jobs_last": SCALE_JOBS - 1},
            )
            connection.execute(
                text(
                    "INSERT INTO job_postings "
                    "(id, job_id, source, source_job_id, source_url, application_url, raw, fetched_at) "
                    "SELECT 'scale-post-' || lpad(g::text, 7, '0'), "
                    "       'scale-job-' || lpad((g % :jobs)::text, 6, '0'), "
                    "       'synthetic-scale', "
                    "       'src-' || g::text, "
                    "       'https://scale.example.invalid/jobs/' || g::text, "
                    "       'http://127.0.0.1:1/apply/' || (g % :jobs)::text, "
                    "       '{}'::json, "
                    "       '2026-12-01T00:00:00+00:00' "
                    "FROM generate_series(0, :postings_last) AS g"
                ),
                {"jobs": SCALE_JOBS, "postings_last": SCALE_POSTINGS - 1},
            )
            connection.execute(
                text(
                    "INSERT INTO applications "
                    "(id, job_id, route_id, profile_id, profile_version, state, target, "
                    " fact_ids, trace, document_version, created_at) "
                    "SELECT 'scale-app-' || lpad(g::text, 5, '0'), "
                    "       'scale-job-' || lpad(g::text, 6, '0'), "
                    "       'scale-route-' || lpad(g::text, 6, '0'), "
                    "       'fixture', :profile_version, 'PREPARED', 'MOCK', "
                    "       '[]'::json, '[]'::json, 1, "
                    "       to_char(timestamptz '2026-01-01T00:00:00Z' + (g / 5) * interval '1 day', "
                    "               'YYYY-MM-DD\"T\"HH24:MI:SS\"+00:00\"') "
                    "FROM generate_series(0, :apps_last) AS g"
                ),
                {"profile_version": profile_version, "apps_last": SCALE_APPLICATIONS - 1},
            )
            connection.execute(text(
                "UPDATE applications SET created_at = to_char("
                "(now() AT TIME ZONE 'UTC') - "
                "(CAST(substring(id from 11) AS integer) / 25) * interval '1 day', "
                "'YYYY-MM-DD\"T\"HH24:MI:SS\"+00:00\"')"
            ))
            connection.execute(
                text(
                    "INSERT INTO job_sources "
                    "(id, provider, tenant, name, enabled, strategy, capabilities, "
                    " poll_interval, concurrency, request_timeout, rate_limit, "
                    " jitter_seconds, health_status, jobs_seen) "
                    "SELECT 'scale-global-' || lpad(g::text, 3, '0'), 'rss', "
                    "       'scale-tenant-' || lpad(g::text, 3, '0'), "
                    "       'Scale Board ' || lpad(g::text, 3, '0'), true, 'API', "
                    "       '{}'::json, 3600, 1, 5, 30, 0, 'HEALTHY', 100 "
                    "FROM generate_series(0, :sources_last) AS g"
                ),
                {"sources_last": SCALE_SOURCES - 1},
            )
            connection.execute(
                text(
                    "INSERT INTO company_job_sources "
                    "(id, company_id, provider, tenant, endpoint, feed_url, "
                    " career_url, collection_strategy, discovered_automatically, confidence) "
                    "SELECT 'scale-source-' || lpad(g::text, 3, '0'), "
                    "       'scale-co-' || lpad(g::text, 4, '0'), 'rss', "
                    "       'scale-tenant-' || lpad(g::text, 3, '0'), "
                    "       'https://scale-' || lpad(g::text, 4, '0') || '.example.invalid/jobs.xml', "
                    "       'https://scale-' || lpad(g::text, 4, '0') || '.example.invalid/jobs.xml', "
                    "       'https://scale-' || lpad(g::text, 4, '0') || '.example.invalid/jobs', "
                    "       'RSS', true, 0.8 "
                    "FROM generate_series(0, :sources_last) AS g"
                ),
                {"sources_last": SCALE_SOURCES - 1},
            )
            connection.execute(
                text(
                    "INSERT INTO source_quality_observations "
                    "(id, configured_source_id, company_source_id, source_endpoint, "
                    " observed_at, succeeded, available, enumerated, accepted) "
                    "SELECT 'scale-quality-' || lpad(g::text, 3, '0'), NULL, "
                    "       'scale-source-' || lpad(g::text, 3, '0'), "
                    "       'https://scale-' || lpad(g::text, 4, '0') || '.example.invalid/jobs.xml', "
                    "       '2026-12-01T00:00:00+00:00', true, true, 100, 100 "
                    "FROM generate_series(0, :sources_last) AS g"
                ),
                {"sources_last": SCALE_SOURCES - 1},
            )
            connection.execute(
                text(
                    "INSERT INTO posting_snapshots "
                    "(id, posting_id, raw, sha256, retrieved_at) "
                    "SELECT 'scale-snap-' || lpad(g::text, 7, '0'), "
                    "       'scale-post-' || lpad(g::text, 7, '0'), '{}'::json, "
                    "       's' || lpad(g::text, 63, '0'), '2026-12-01T00:00:00+00:00' "
                    "FROM generate_series(0, :postings_last) AS g"
                ),
                {"postings_last": SCALE_POSTINGS - 1},
            )
            connection.execute(
                text(
                    "INSERT INTO posting_value_candidates "
                    "(id, posting_id, posting_snapshot_id, company_source_id, "
                    " quality_observation_id, observed_at, normalized, application_url) "
                    "SELECT 'scale-candidate-' || lpad(g::text, 7, '0'), "
                    "       'scale-post-' || lpad(g::text, 7, '0'), "
                    "       'scale-snap-' || lpad(g::text, 7, '0'), "
                    "       'scale-source-' || lpad((g % :sources)::text, 3, '0'), "
                    "       'scale-quality-' || lpad((g % :sources)::text, 3, '0'), "
                    "       '2026-12-01T00:00:00+00:00', "
                    "       json_build_object('attributes', json_build_object("
                    "         'source_id', 'scale-global-' || lpad((g % :sources)::text, 3, '0'))), "
                    "       'http://127.0.0.1:1/apply/' || (g % :jobs)::text "
                    "FROM generate_series(0, :postings_last) AS g"
                ),
                {
                    "sources": SCALE_SOURCES,
                    "jobs": SCALE_JOBS,
                    "postings_last": SCALE_POSTINGS - 1,
                },
            )
            connection.execute(
                text(
                    "INSERT INTO posting_value_candidates "
                    "(id, posting_id, posting_snapshot_id, company_source_id, "
                    " quality_observation_id, observed_at, normalized, application_url) "
                    "VALUES "
                    "('scale-candidate-bad-number', 'scale-post-0000000', 'scale-snap-0000000', "
                    " 'scale-source-000', 'scale-quality-000', '2026-12-01T00:00:00+00:00', "
                    " '{\"attributes\": {\"source_id\": 123}}'::json, 'http://127.0.0.1:1/apply/0'), "
                    "('scale-candidate-bad-bool', 'scale-post-0000000', 'scale-snap-0000000', "
                    " 'scale-source-000', 'scale-quality-000', '2026-12-01T00:00:00+00:00', "
                    " '{\"attributes\": {\"source_id\": true}}'::json, 'http://127.0.0.1:1/apply/0'), "
                    "('scale-candidate-bad-empty', 'scale-post-0000000', 'scale-snap-0000000', "
                    " 'scale-source-000', 'scale-quality-000', '2026-12-01T00:00:00+00:00', "
                    " '{\"attributes\": {\"source_id\": \"\"}}'::json, 'http://127.0.0.1:1/apply/0'), "
                    "('scale-candidate-bad-array', 'scale-post-0000000', 'scale-snap-0000000', "
                    " 'scale-source-000', 'scale-quality-000', '2026-12-01T00:00:00+00:00', "
                    " '{\"attributes\": {\"source_id\": [\"scale-global-000\"]}}'::json, "
                    " 'http://127.0.0.1:1/apply/0'), "
                    "('scale-candidate-bad-object', 'scale-post-0000000', 'scale-snap-0000000', "
                    " 'scale-source-000', 'scale-quality-000', '2026-12-01T00:00:00+00:00', "
                    " '{\"attributes\": \"not-an-object\"}'::json, 'http://127.0.0.1:1/apply/0'), "
                    "('scale-candidate-bad-top-level', 'scale-post-0000000', 'scale-snap-0000000', "
                    " 'scale-source-000', 'scale-quality-000', '2026-12-01T00:00:00+00:00', "
                    " '{\"source_id\": \"scale-global-000\"}'::json, 'http://127.0.0.1:1/apply/0'), "
                    "('scale-candidate-bad-missing', 'scale-post-0000000', 'scale-snap-0000000', "
                    " 'scale-source-000', 'scale-quality-000', '2026-12-01T00:00:00+00:00', "
                    " '{}'::json, 'http://127.0.0.1:1/apply/0')"
                )
            )
            recent_discovery = (
                datetime.now(timezone.utc) - timedelta(hours=12)
            ).isoformat()
            connection.execute(
                text(
                    "INSERT INTO audit_events (id, entity_id, action, payload, timestamp) "
                    "SELECT 'scale-discovery-' || lpad(g::text, 6, '0'), 'fixture', "
                    "       'JOB_DISCOVERED', "
                    "       json_build_object('job_id', 'scale-job-' || lpad(g::text, 6, '0')), "
                    "       :discovery_timestamp "
                    "FROM generate_series(0, :jobs_last) AS g"
                ),
                {
                    "discovery_timestamp": recent_discovery,
                    "jobs_last": SCALE_JOBS - 1,
                },
            )
            for table in (
                m.companies, m.jobs, m.routes, m.postings, m.applications,
                m.job_sources, m.company_sources, m.source_quality_observations,
                m.posting_snapshots, m.posting_value_candidates, m.audit,
            ):
                connection.exec_driver_sql("ANALYZE " + table.name)
        seed_elapsed = time.perf_counter() - seed_started

        with self.store.engine.connect() as connection:
            counts = {
                "companies": connection.execute(text("SELECT COUNT(*) FROM companies")).scalar_one(),
                "jobs": connection.execute(text("SELECT COUNT(*) FROM canonical_jobs")).scalar_one(),
                "postings": connection.execute(text("SELECT COUNT(*) FROM job_postings")).scalar_one(),
                "applications": connection.execute(text("SELECT COUNT(*) FROM applications")).scalar_one(),
                "sources": connection.execute(text("SELECT COUNT(*) FROM company_job_sources")).scalar_one(),
                "candidates": connection.execute(text("SELECT COUNT(*) FROM posting_value_candidates")).scalar_one(),
            }
        self.assertEqual(counts["companies"], SCALE_COMPANIES)
        self.assertEqual(counts["sources"], SCALE_SOURCES)
        self.assertEqual(counts["jobs"], SCALE_JOBS)
        self.assertEqual(counts["postings"], SCALE_POSTINGS)
        self.assertEqual(counts["applications"], SCALE_APPLICATIONS)
        self.assertEqual(counts["candidates"], SCALE_POSTINGS + 7)

        jobs_started = time.perf_counter()
        jobs_p1 = self.client.get("/jobs", params={"profile_id": "fixture", "limit": SCALE_PAGE_SIZE})
        jobs_p1_elapsed = time.perf_counter() - jobs_started
        self.assertEqual(jobs_p1.status_code, 200, jobs_p1.text)
        jobs_p1_body = jobs_p1.json()
        self.assertEqual(len(jobs_p1_body["jobs"]), SCALE_PAGE_SIZE)
        self.assertTrue(jobs_p1_body["has_more"])
        self.assertIsInstance(jobs_p1_body["next_cursor"], str)

        jobs_p2 = self.client.get(
            "/jobs",
            params={"profile_id": "fixture", "limit": SCALE_PAGE_SIZE, "cursor": jobs_p1_body["next_cursor"]},
        )
        self.assertEqual(jobs_p2.status_code, 200, jobs_p2.text)
        jobs_p2_body = jobs_p2.json()
        self.assertEqual(len(jobs_p2_body["jobs"]), SCALE_PAGE_SIZE)
        p1_job_ids = {row["id"] for row in jobs_p1_body["jobs"]}
        p2_job_ids = {row["id"] for row in jobs_p2_body["jobs"]}
        self.assertFalse(p1_job_ids & p2_job_ids)

        apps_started = time.perf_counter()
        apps_p1 = self.client.get(
            "/applications",
            params={"profile_id": "fixture", "view": "history", "limit": SCALE_PAGE_SIZE},
        )
        apps_p1_elapsed = time.perf_counter() - apps_started
        self.assertEqual(apps_p1.status_code, 200, apps_p1.text)
        apps_p1_body = apps_p1.json()
        self.assertEqual(apps_p1_body["total_count"], SCALE_APPLICATIONS)
        self.assertEqual(len(apps_p1_body["applications"]), SCALE_PAGE_SIZE)
        self.assertTrue(apps_p1_body["has_more"])
        self.assertIsInstance(apps_p1_body["next_cursor"], str)

        apps_p2 = self.client.get(
            "/applications",
            params={
                "profile_id": "fixture",
                "view": "history",
                "limit": SCALE_PAGE_SIZE,
                "cursor": apps_p1_body["next_cursor"],
            },
        )
        self.assertEqual(apps_p2.status_code, 200, apps_p2.text)
        apps_p2_body = apps_p2.json()
        self.assertEqual(len(apps_p2_body["applications"]), SCALE_PAGE_SIZE)
        p1_app_ids = {row["id"] for row in apps_p1_body["applications"]}
        p2_app_ids = {row["id"] for row in apps_p2_body["applications"]}
        self.assertFalse(p1_app_ids & p2_app_ids)

        legacy_apps = self.client.get("/applications", params={"profile_id": "fixture"})
        self.assertEqual(legacy_apps.status_code, 200, legacy_apps.text)
        legacy_apps_body = legacy_apps.json()
        self.assertEqual(legacy_apps_body["pending_count"], SCALE_APPLICATIONS)
        self.assertEqual(len(legacy_apps_body["applications"]), 200)

        analytics_response, analytics_measured, analytics_elapsed = self._measure(
            lambda: self.client.get(
                "/profiles/fixture/analytics", params={"days": 90}
            ),
            replay_limit=SCALE_SOURCES + 1,
        )
        analytics_status = analytics_response.status_code
        attribution_queries = [
            (statement, returned)
            for statement, _params, returned in analytics_measured
            if "job_postings" in statement.lower()
            or "posting_value_candidates" in statement.lower()
        ]
        analytics_observation = {
            "status": analytics_status,
            "elapsed_s": round(analytics_elapsed, 4),
            "attribution_query_count": len(attribution_queries),
            "max_attribution_rows": (
                max(returned for _, returned in attribution_queries)
                if attribution_queries else None
            ),
        }
        if analytics_status == 200:
            report = analytics_response.json()
            analytics_observation.update({
                "jobs_total": report.get("jobs", {}).get("total"),
                "applications_total": report.get("applications", {}).get("total"),
                "source_rows": len(report.get("source_effectiveness", [])),
                "company_source_rows": len(report.get("company_source_effectiveness", [])),
            })

        print("MJREQ231_SCALE_TARGETS_POSTGRES_RESULT " + repr({
            "counts": counts,
            "page_size": SCALE_PAGE_SIZE,
            "seed_s": round(seed_elapsed, 4),
            "jobs_page1_s": round(jobs_p1_elapsed, 4),
            "applications_history_page1_s": round(apps_p1_elapsed, 4),
            "jobs_page1_count": len(jobs_p1_body["jobs"]),
            "jobs_page2_count": len(jobs_p2_body["jobs"]),
            "applications_history_page1_count": len(apps_p1_body["applications"]),
            "applications_history_page2_count": len(apps_p2_body["applications"]),
            "applications_legacy_count": len(legacy_apps_body["applications"]),
            "applications_pending_count": legacy_apps_body["pending_count"],
            "analytics": analytics_observation,
        }))

        self.assertEqual(analytics_status, 200, analytics_response.text)
        report = analytics_response.json()
        self.assertEqual(report["jobs"]["total"], SCALE_JOBS)
        self.assertEqual(report["applications"]["total"], SCALE_APPLICATIONS)
        expected_jobs_per_source = SCALE_JOBS // SCALE_SOURCES
        expected_apps_per_source = SCALE_APPLICATIONS // SCALE_SOURCES
        self.assertEqual(len(report["source_effectiveness"]), SCALE_SOURCES)
        for row in report["source_effectiveness"]:
            self.assertEqual(row["jobs"], expected_jobs_per_source)
            self.assertEqual(row["jobs_with_applications"], expected_apps_per_source)
            self.assertEqual(row["application_rate"], 20.0)
        self.assertEqual(len(report["company_source_effectiveness"]), SCALE_SOURCES)
        for row in report["company_source_effectiveness"]:
            self.assertEqual(row["jobs"], expected_jobs_per_source)
            self.assertEqual(row["jobs_with_applications"], expected_apps_per_source)
            self.assertEqual(row["application_rate"], 20.0)
        self.assertEqual(report["source_attribution_coverage"], {
            "jobs_with_global_source": SCALE_JOBS,
            "jobs_without_global_source": 0,
            "jobs_with_company_source": SCALE_JOBS,
            "jobs_without_company_source": 0,
        })
        self.assertIsNone(report["average_match"]["value"])
        self.assertEqual(report["average_match"]["sample_size"], 0)
        self.assertEqual(report["salary_distribution"], [])
        self.assertTrue(attribution_queries)
        for statement, returned in attribution_queries:
            self.assertIn("count(distinct", statement.lower())
            self.assertLessEqual(returned, SCALE_SOURCES, statement)

        source_started = time.perf_counter()
        source_response = self.client.get(
            "/analytics/source-attribution", params={"profile_id": "fixture"}
        )
        source_elapsed = time.perf_counter() - source_started
        self.assertEqual(source_response.status_code, 200, source_response.text)
        source_report = source_response.json()
        self.assertEqual(source_report["total_jobs"], SCALE_JOBS)
        self.assertEqual(source_report["sampled_jobs"], 5000)
        self.assertTrue(source_report["truncated"])
        self.assertEqual(len(source_report["jobs"]), 5000)
        source_job_ids = [row["job_id"] for row in source_report["jobs"]]
        self.assertEqual(source_job_ids, sorted(source_job_ids))
        self.assertEqual(source_report["candidate_sample"], {
            "sampled": 50_000,
            "total_count": 50_007,
            "truncated": True,
        })
        self.assertEqual(source_report["fastest_discovery"]["sources_total_count"], SCALE_SOURCES)
        self.assertFalse(source_report["fastest_discovery"]["sources_truncated"])
        self.assertEqual(len(source_report["fastest_discovery"]["sources"]), SCALE_SOURCES)
        self.assertEqual(source_report["fastest_discovery"]["compared_jobs"], 0)
        self.assertEqual(source_report["coverage"], {
            "total_jobs": SCALE_JOBS,
            "sampled_jobs": 5000,
            "first_discovered": 5000,
            "authoritative_posting": 0,
            "application_source": 0,
        })
        print("MJREQ231_SOURCE_ATTRIBUTION_POSTGRES_RESULT " + repr({
            "status": source_response.status_code,
            "elapsed_s": round(source_elapsed, 4),
            "jobs_shown": len(source_report["jobs"]),
            "candidate_sample": source_report["candidate_sample"],
            "fastest_sources": len(source_report["fastest_discovery"]["sources"]),
            "coverage": source_report["coverage"],
        }))

    def test_advisor_company_report_batches_application_reads_on_postgresql(self):
        profile_version = self.store.profile("fixture")["version"]
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert(), [
                {"id": "advisor-pg-company-a", "name": "Advisor PG Company A",
                 "domain": "advisor-pg-a.example.invalid"},
                {"id": "advisor-pg-company-b", "name": "Advisor PG Company B",
                 "domain": "advisor-pg-b.example.invalid"},
            ])
            connection.execute(
                text(
                    "INSERT INTO canonical_jobs "
                    "(id, company_id, requisition, title, description, skills, "
                    " location, remote_type, attributes) "
                    "SELECT 'advisor-pg-job-' || lpad(g::text, 4, '0'), "
                    "       CASE WHEN g < 600 THEN 'advisor-pg-company-a' "
                    "            ELSE 'advisor-pg-company-b' END, "
                    "       'advisor-pg-req-' || lpad(g::text, 4, '0'), "
                    "       'Advisor PG Role ' || lpad(g::text, 4, '0'), "
                    "       'Synthetic advisor scale fixture.', "
                    "       '[]'::json, 'Remote', 'REMOTE', '{}'::json "
                    "FROM generate_series(0, 1199) AS g"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO application_routes "
                    "(id, job_id, company_id, provider, tenant, requisition, url) "
                    "SELECT 'advisor-pg-route-' || lpad(g::text, 4, '0'), "
                    "       'advisor-pg-job-' || lpad(g::text, 4, '0'), "
                    "       CASE WHEN g < 600 THEN 'advisor-pg-company-a' "
                    "            ELSE 'advisor-pg-company-b' END, "
                    "       'fixture', 'advisor-pg-fixture', "
                    "       'advisor-pg-req-' || lpad(g::text, 4, '0'), "
                    "       'http://127.0.0.1:1/advisor/' || g::text "
                    "FROM generate_series(0, 1199) AS g"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO applications "
                    "(id, job_id, route_id, profile_id, profile_version, state, "
                    " target, fact_ids, trace, document_version, created_at) "
                    "SELECT 'advisor-pg-app-' || lpad(g::text, 4, '0'), "
                    "       'advisor-pg-job-' || lpad(g::text, 4, '0'), "
                    "       'advisor-pg-route-' || lpad(g::text, 4, '0'), "
                    "       'fixture', :profile_version, 'PREPARED', 'MOCK', "
                    "       '[]'::json, '{}'::json, 1, '2026-01-02T12:00:00+00:00' "
                    "FROM generate_series(0, 1199) AS g"
                ),
                {"profile_version": profile_version},
            )
            audit = []
            for application_id, status, sequence, timestamp in (
                ("advisor-pg-app-0000", "APPLIED", 1, "2026-01-03T10:00:00+00:00"),
                ("advisor-pg-app-0000", "INTERVIEW", 2, "2026-01-04T10:00:00+00:00"),
                ("advisor-pg-app-1100", "OFFER", 1, "2026-01-06T10:00:00+00:00"),
            ):
                audit.append({
                    "id": f"advisor-pg-event-{application_id}-{sequence}",
                    "entity_id": identity(
                        "application-tracking", "fixture", application_id),
                    "action": "APPLICATION_PIPELINE_STATUS",
                    "payload": {
                        "status": status, "attribution": "USER_REPORTED",
                        "sequence": sequence,
                    },
                    "timestamp": timestamp,
                })
            connection.execute(m.audit.insert(), audit)
            for table in (m.companies, m.jobs, m.routes, m.applications, m.audit):
                connection.exec_driver_sql("ANALYZE " + table.name)

        response, measured, elapsed = self._measure(
            lambda: self.client.get(
                "/profiles/fixture/advisor/company-report",
                params={"start_date": "2026-01-01", "end_date": "2026-01-31"},
            ),
            replay_limit=501,
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["companies"], [
            {
                "company_id": "advisor-pg-company-a",
                "company": "Advisor PG Company A",
                "applications_created": 600,
                "milestone_application_count": 1,
                "milestones": {"APPLIED": 1, "INTERVIEW": 1},
            },
            {
                "company_id": "advisor-pg-company-b",
                "company": "Advisor PG Company B",
                "applications_created": 600,
                "milestone_application_count": 1,
                "milestones": {"OFFER": 1},
            },
        ])
        application_queries = [
            (statement, returned) for statement, _params, returned in measured
            if "from applications" in statement.lower()
        ]
        self.assertEqual(len(application_queries), 3)
        for statement, returned in application_queries:
            self.assertIn("LIMIT", statement.upper())
            self.assertLessEqual(returned, 500, statement)
        print("MJREQ231_ADVISOR_REPORT_POSTGRES_RESULT " + repr({
            "status": response.status_code,
            "elapsed_s": round(elapsed, 4),
            "application_queries": len(application_queries),
            "max_application_rows": max(returned for _, returned in application_queries),
        }))


if __name__ == "__main__":
    unittest.main()
