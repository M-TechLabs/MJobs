"""MJ-REQ-231: company-source page work must not grow with the stored source count.

Deterministic SQLite fixture with thousands of sources. It measures statements and
returned rows, never elapsed time.
"""
import copy
from pathlib import Path
import random
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import event

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery import sources
from tests.integration.test_spine import PROFILE

COMPANIES = 500
SOURCES_PER_COMPANY = 6
TOTAL_SOURCES = COMPANIES * SOURCES_PER_COMPANY
PAGE_SIZE = 40
LEGACY_PAGE_SIZE = 100
# Companies 0..6 hold the whole first page (6 * 7 = 42 >= 40).
FIRST_PAGE_COMPANIES = range(7)
EVENTS_PER_SOURCE = 25
HISTORY_CAP = 20
ENROLLMENTS_PER_COMPANY = 30
REVIEW = "COMPANY_SOURCE_REVIEW_REQUIRED"

# One availability rule per source slot, so neighbouring sources always disagree.
# Each observation is (hour, available, endpoint_is_current).
AVAILABILITY_RULES = (
    (((1, False, True), (2, True, True)), "ENABLED"),   # newer available wins
    (((1, True, True), (2, False, True)), REVIEW),      # newer unavailable wins
    (((1, False, True), (2, None, True)), REVIEW),      # unknown never overrides
    (((1, True, True), (2, False, False)), "ENABLED"),  # superseded endpoint ignored
    ((), "ENABLED"),                                    # no evidence is not absence
    (((1, True, True), (1, False, True)), REVIEW),      # equal time: highest id wins
)


def _company_id(company):
    return f"company-{company:04d}"


def _source_id(company, slot):
    return f"source-{company:04d}-{slot}"


def _event_id(source_id, index):
    return f"event-{source_id}-{index:02d}"


def _timestamp(index):
    # Events 4 and 5 share a time, straddling the 20-event cut-off.
    return f"2026-11-{(5 if index == 4 else index) + 1:02d}T00:00:00+00:00"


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
            # Newer than every counted event: it must not take a history slot.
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
    # Insertion order must not be what produces "latest".
    random.Random(232).shuffle(audit)
    random.Random(232).shuffle(observations)
    with store.engine.begin() as connection:
        connection.execute(m.companies.insert(), companies)
        connection.execute(m.company_sources.insert(), rows)
        connection.execute(m.audit.insert(), audit)
        connection.execute(m.source_quality_observations.insert(), observations)


def _measure(store, call):
    """Run call, then count the rows each SELECT it issued returns."""
    statements = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            statements.append((statement, parameters))

    event.listen(store.engine, "before_cursor_execute", capture)
    try:
        result = call()
    finally:
        event.remove(store.engine, "before_cursor_execute", capture)
    with store.engine.connect() as connection:
        measured = [
            (statement, parameters, connection.exec_driver_sql(
                f"SELECT COUNT(*) FROM ({statement}) AS measured", tuple(parameters)).scalar_one())
            for statement, parameters in statements
        ]
    return result, measured


def _is_history(statement):
    return "row_number() over" in statement.lower() and "audit_events" in statement.lower()


def _is_latest_availability(statement):
    return "row_number() over" in statement.lower() and "source_quality_observations" in statement.lower()


class CompanySourceViewScaleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        root = Path(cls.temp.name)
        cls.store = Store(f"sqlite:///{(root / 'scale.db').as_posix()}")
        cls.store.migrate()
        cls.store.bind_workspace_mode("FIXTURE")
        cls.store.save_profile(copy.deepcopy(PROFILE))
        other = copy.deepcopy(PROFILE)
        other["id"], other["email"] = "other-profile", "other@example.invalid"
        cls.store.save_profile(other)
        cls.client = TestClient(create_app(cls.store, "http://127.0.0.1:8090", root,
                                           operation_mode="FIXTURE"))
        _seed(cls.store, FIRST_PAGE_COMPANIES)
        cls.small_body, cls.small = cls._request_first_page()
        _seed(cls.store, range(len(FIRST_PAGE_COMPANIES), COMPANIES))
        cls.body, cls.large = cls._request_first_page()

    @classmethod
    def tearDownClass(cls):
        cls.store.engine.dispose()
        cls.temp.cleanup()

    @classmethod
    def _request_first_page(cls):
        response, measured = _measure(cls.store, lambda: cls.client.get(
            "/company-sources/view", params={"profile_id": "fixture", "limit": PAGE_SIZE}))
        assert response.status_code == 200, response.text
        return response.json(), measured

    def _assert_row_and_query_limits(self, measured, page_size=PAGE_SIZE):
        history = [item for item in measured if _is_history(item[0])]
        availability = [item for item in measured if _is_latest_availability(item[0])]
        self.assertEqual(len(history), 1)
        self.assertEqual(len(availability), 1)
        self.assertIn("LIMIT", history[0][0].upper())
        self.assertIn(page_size * HISTORY_CAP, history[0][1])
        self.assertEqual(history[0][2], page_size * HISTORY_CAP)
        self.assertIn("LIMIT", availability[0][0].upper())
        self.assertIn(page_size, availability[0][1])
        self.assertLessEqual(availability[0][2], page_size)
        for statement, _parameters, returned in measured:
            if not _is_history(statement):
                self.assertLessEqual(returned, page_size, statement)

    def test_thousands_of_sources_do_not_change_first_page_work(self):
        self.assertEqual(self.small_body["total_count"], len(FIRST_PAGE_COMPANIES) * SOURCES_PER_COMPANY)
        self.assertEqual(self.body["total_count"], TOTAL_SOURCES)
        self.assertEqual(len(self.body["company_sources"]), PAGE_SIZE)
        # The quality score ages with the wall clock; everything else must match.
        small_rows, large_rows = (
            [{key: value for key, value in row.items() if key != "quality"} for row in body["company_sources"]]
            for body in (self.small_body, self.body)
        )
        self.assertEqual(large_rows, small_rows)
        self.assertEqual([(statement, rows) for statement, _, rows in self.large],
                         [(statement, rows) for statement, _, rows in self.small])
        self._assert_row_and_query_limits(self.large)

    def test_middle_and_last_pages_keep_the_same_limits(self):
        for offset in (TOTAL_SOURCES // 2, TOTAL_SOURCES - PAGE_SIZE):
            with self.subTest(offset=offset):
                page, measured = _measure(self.store, lambda: sources.list_company_source_view_page(
                    self.store, "fixture", limit=PAGE_SIZE, offset=offset))
                self.assertEqual(len(page["company_sources"]), PAGE_SIZE)
                self.assertEqual(page["total_count"], TOTAL_SOURCES)
                self._assert_row_and_query_limits(measured)

    def test_legacy_request_without_params_is_bounded_to_one_page(self):
        response, measured = _measure(self.store, lambda: self.client.get(
            "/company-sources/view", params={"profile_id": "fixture"}))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["total_count"], TOTAL_SOURCES)
        self.assertEqual(body["limit"], LEGACY_PAGE_SIZE)
        self.assertEqual(len(body["company_sources"]), LEGACY_PAGE_SIZE)
        self.assertTrue(body["has_more"])
        self.assertIsInstance(body["next_cursor"], str)
        explicit = self.client.get(
            "/company-sources/view",
            params={"profile_id": "fixture", "limit": LEGACY_PAGE_SIZE},
        )
        self.assertEqual(explicit.status_code, 200)
        explicit_body = explicit.json()

        def without_quality(rows):
            return [{key: value for key, value in row.items() if key != "quality"} for row in rows]

        for key in ("total_count", "limit", "has_more", "next_cursor"):
            self.assertEqual(body[key], explicit_body[key])
        self.assertEqual(
            without_quality(body["company_sources"]),
            without_quality(explicit_body["company_sources"]),
        )
        self._assert_row_and_query_limits(measured, page_size=LEGACY_PAGE_SIZE)

        follow_up = self.client.get(
            "/company-sources/view",
            params={"profile_id": "fixture", "limit": 1, "cursor": body["next_cursor"]},
        )
        self.assertEqual(follow_up.status_code, 200)
        self.assertEqual(
            follow_up.json()["company_sources"][0]["id"],
            sources.list_company_source_view_page(
                self.store, "fixture", limit=1, offset=LEGACY_PAGE_SIZE)["company_sources"][0]["id"],
        )

    def test_each_source_returns_its_own_latest_twenty_events(self):
        for row in self.body["company_sources"]:
            newest = range(EVENTS_PER_SOURCE - 1, EVENTS_PER_SOURCE - 1 - HISTORY_CAP, -1)
            self.assertEqual([item["id"] for item in row["provenance"]["events"]],
                             [_event_id(row["id"], index) for index in newest])
            self.assertEqual({item["details"]["company_source_id"] for item in row["provenance"]["events"]},
                             {row["id"]})

    def test_history_query_does_not_parse_payloads_of_uncounted_actions(self):
        statement, parameters, _rows = next(item for item in self.large if _is_history(item[0]))
        parsed = []
        parser = sqlite3.connect(":memory:")
        reader = sqlite3.connect(self.store.engine.url.database)

        def counting_json_extract(document, path):
            parsed.append("company_source_id" in document)
            return parser.execute("SELECT json_extract(?, ?)", (document, path)).fetchone()[0]

        try:
            reader.create_function("json_extract", 2, counting_json_extract)
            returned = len(reader.execute(statement, tuple(parameters)).fetchall())
        finally:
            reader.close()
            parser.close()
        self.assertEqual(returned, PAGE_SIZE * HISTORY_CAP)
        self.assertTrue(parsed)
        # Enrollment payloads carry no source key and their action is not history.
        self.assertEqual(parsed.count(False), 0)
        # The audit lookup is bounded to the page's companies and sources. All
        # 3,000 stored sources hold 75,000 history payloads; a page must parse
        # only the payloads belonging to its seven companies (42 sources).
        page_scope_payloads = len(FIRST_PAGE_COMPANIES) * SOURCES_PER_COMPANY * EVENTS_PER_SOURCE
        self.assertLessEqual(len(parsed), page_scope_payloads * 3)

    def test_audit_queries_use_the_company_scan_index(self):
        audit_statements = [(statement, parameters) for statement, parameters, _rows in self.large
                            if "audit_events" in statement]
        self.assertEqual(len(audit_statements), 2)
        with self.store.engine.connect() as connection:
            for statement, parameters in audit_statements:
                plan = [tuple(row) for row in connection.exec_driver_sql(
                    "EXPLAIN QUERY PLAN " + statement, tuple(parameters)).fetchall()]
                detail = " ".join(str(row[3]) for row in plan)
                self.assertNotIn("SCAN audit_events", detail)
                self.assertIn(
                    "USING INDEX ix_audit_events_action_entity_timestamp", detail)

    def test_latest_current_endpoint_availability_decides_review(self):
        statuses = {row["id"]: row["status"] for row in self.body["company_sources"]}
        for company in range(PAGE_SIZE // SOURCES_PER_COMPANY):
            for slot, (_observations, expected) in enumerate(AVAILABILITY_RULES):
                with self.subTest(company=company, slot=slot):
                    self.assertEqual(statuses[_source_id(company, slot)], expected)


if __name__ == "__main__":
    unittest.main()
