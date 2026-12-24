"""MJ-REQ-231: bounded company-source page work on disposable PostgreSQL.

Opt-in probe for a disposable loopback PostgreSQL fixture:

    MJOBS_RUN_MJREQ231_TIMING=1 python -m pytest -q -s \
        tests/integration/test_company_source_view_scale_232_postgres.py

Run it through ``python -m tools.dev_fixture_guard run --profile postgres -- ...``.
This is deliberately a modest single-process fixture (400 companies, 2,000
sources, about 58,000 audit rows), not a benchmark and not the full
hundreds-of-thousands target. Elapsed times are printed as observations only.
"""
import copy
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
from packages.persistence.store import Store
from tests.integration.test_company_source_view_scale_232 import (
    AVAILABILITY_RULES, HISTORY_CAP, PAGE_SIZE, _company_id, _event_id,
    _is_history, _is_latest_availability, _source_id, _timestamp,
)
from tests.integration.test_lever_form_review_flow import _disposable_postgres_url
from tests.integration.test_spine import PROFILE

POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")
RUN_SCALE = os.environ.get("MJOBS_RUN_MJREQ231_TIMING") == "1"
COMPANIES = 400
SOURCES_PER_COMPANY = 5
TOTAL_SOURCES = COMPANIES * SOURCES_PER_COMPANY
FIRST_PAGE_COMPANIES = range(8)
EVENTS_PER_SOURCE = 25
ENROLLMENTS_PER_COMPANY = 8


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
@unittest.skipUnless(RUN_SCALE, "Set MJOBS_RUN_MJREQ231_TIMING=1 for the bounded PostgreSQL scale probe")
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

    def _measure(self, call):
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
        with self.store.engine.connect() as connection:
            for statement, parameters in statements:
                params = parameters if isinstance(parameters, Mapping) else tuple(parameters)
                returned = connection.exec_driver_sql(
                    f"SELECT COUNT(*) FROM ({statement}) AS measured", params).scalar_one()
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
        }))


if __name__ == "__main__":
    unittest.main()
