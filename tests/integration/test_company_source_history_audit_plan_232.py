"""MJ-REQ-231: page-scoped company-source history parity and index plan checks."""
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql, sqlite

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.sources import (
    _COMPANY_SOURCE_HISTORY_ACTIONS,
    _company_source_history_page_query,
    list_company_source_view_page,
)
from tests.integration.test_spine import PROFILE


COMPANY_A = "company-a"
COMPANY_B = "company-b"
COMPANY_C = "company-c"
SOURCE_A = "source-a"
SOURCE_B = "source-b"
SOURCE_C = "source-c"
BASE = datetime(2026, 11, 1, tzinfo=timezone.utc)


def _event(event_id, entity_id, action, when, source_id):
    return {
        "id": event_id,
        "entity_id": entity_id,
        "action": action,
        "timestamp": when.isoformat(),
        "payload": {"company_source_id": source_id},
    }


def _fixture_events():
    events = []
    for index in range(24):
        events.append(_event(
            f"event-a-{index:02d}", SOURCE_A, "COMPANY_SOURCE_REFRESHED",
            BASE + timedelta(minutes=index), SOURCE_A,
        ))
    events.extend([
        _event(
            "event-a-tie-a", SOURCE_A, "COMPANY_SOURCE_REFRESHED",
            BASE + timedelta(minutes=24), SOURCE_A,
        ),
        _event(
            "event-a-tie-b", SOURCE_A, "COMPANY_SOURCE_REFRESHED",
            BASE + timedelta(minutes=24), SOURCE_A,
        ),
        _event(
            "event-a-discovered", COMPANY_A, "COMPANY_SOURCE_DISCOVERED",
            BASE + timedelta(hours=2), SOURCE_A,
        ),
        _event(
            "event-a-feed", COMPANY_A, "COMPANY_FEED_IMPORT_COMPLETE",
            BASE + timedelta(hours=3), SOURCE_A,
        ),
        _event(
            "event-a-failed", SOURCE_A, "COMPANY_SOURCE_REFRESH_FAILED",
            BASE + timedelta(hours=1), SOURCE_A,
        ),
    ])
    for index, action in enumerate(_COMPANY_SOURCE_HISTORY_ACTIONS):
        entity_id = COMPANY_B if action == "COMPANY_SOURCE_DISCOVERED" else SOURCE_B
        events.append(_event(
            f"event-b-action-{index}", entity_id, action,
            BASE + timedelta(days=2, minutes=index), SOURCE_B,
        ))
    for index in range(20):
        events.append(_event(
            f"event-b-old-{index:02d}", SOURCE_B, "COMPANY_SOURCE_REFRESHED",
            BASE + timedelta(minutes=index), SOURCE_B,
        ))
    events.extend([
        _event(
            "trap-unrelated", SOURCE_A, "UNRELATED_ACTION",
            BASE + timedelta(hours=5), SOURCE_A,
        ),
        _event(
            "trap-entity", "other-entity", "COMPANY_SOURCE_REFRESHED",
            BASE + timedelta(hours=5), SOURCE_A,
        ),
        _event(
            "trap-source", SOURCE_A, "COMPANY_SOURCE_REFRESHED",
            BASE + timedelta(hours=5), SOURCE_C,
        ),
        _event(
            "event-c-refresh", SOURCE_C, "COMPANY_SOURCE_REFRESHED",
            BASE + timedelta(days=2), SOURCE_C,
        ),
        _event(
            "event-c-discovered", COMPANY_C, "COMPANY_SOURCE_DISCOVERED",
            BASE + timedelta(days=2, minutes=1), SOURCE_C,
        ),
    ])
    return events


def _expected_history(events, page_ids, entity_ids):
    allowed_actions = set(_COMPANY_SOURCE_HISTORY_ACTIONS)
    selected = [
        event for event in events
        if event["action"] in allowed_actions
        and event["entity_id"] in entity_ids
        and event["payload"].get("company_source_id") in page_ids
    ]
    by_source = {}
    for event in selected:
        by_source.setdefault(event["payload"]["company_source_id"], []).append(event)
    expected = []
    for source_id in sorted(page_ids):
        newest = sorted(
            by_source.get(source_id, []),
            key=lambda event: (event["timestamp"], event["id"]),
            reverse=True,
        )[:20]
        expected.extend((event["id"], source_id, rank) for rank, event in enumerate(newest, 1))
    return expected


class CompanySourceHistoryAuditPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        root = Path(cls.temp.name)
        cls.store = Store(f"sqlite:///{(root / 'history-plan.db').as_posix()}")
        cls.store.migrate()
        cls.store.bind_workspace_mode("PERSONAL")
        cls.store.save_profile(copy.deepcopy(PROFILE))
        other = copy.deepcopy(PROFILE)
        other["id"], other["email"] = "other-profile", "other@example.invalid"
        cls.store.save_profile(other)
        cls.events = _fixture_events()
        companies = [
            {"id": COMPANY_A, "name": "A Employer", "domain": "a.example.invalid"},
            {"id": COMPANY_B, "name": "B Employer", "domain": "b.example.invalid"},
            {"id": COMPANY_C, "name": "C Employer", "domain": "c.example.invalid"},
        ]
        sources = [
            {
                "id": source_id, "company_id": company_id, "provider": "rss",
                "tenant": f"tenant-{source_id}", "endpoint": f"https://{source_id}.example.invalid/jobs.xml",
                "feed_url": f"https://{source_id}.example.invalid/jobs.xml",
                "career_url": f"https://{source_id}.example.invalid/jobs",
                "collection_strategy": "RSS", "discovered_automatically": True,
                "confidence": 0.8, "enabled": True, "origin": "AUTO_DISCOVERED", "priority": "NORMAL",
            }
            for source_id, company_id in (
                (SOURCE_A, COMPANY_A), (SOURCE_B, COMPANY_B), (SOURCE_C, COMPANY_C),
            )
        ]
        profile_events = [
            {
                "id": "profile-fixture-a", "entity_id": "fixture", "action": "COMPANY_DISCOVERED",
                "timestamp": BASE.isoformat(), "payload": {"company_id": COMPANY_A},
            },
            {
                "id": "profile-other-b", "entity_id": "other-profile",
                "action": "COMPANY_SOURCE_ENROLLED",
                "timestamp": BASE.isoformat(), "payload": {"company_id": COMPANY_B},
            },
        ]
        with cls.store.engine.begin() as connection:
            connection.execute(m.companies.insert(), companies)
            connection.execute(m.company_sources.insert(), sources)
            connection.execute(m.audit.insert(), cls.events + profile_events)
            connection.exec_driver_sql("ANALYZE audit_events")

    @classmethod
    def tearDownClass(cls):
        cls.store.engine.dispose()
        cls.temp.cleanup()

    def _page_inputs(self):
        return [SOURCE_A, SOURCE_B], [SOURCE_A, SOURCE_B, COMPANY_A, COMPANY_B]

    def _rows(self, query):
        with self.store.engine.connect() as connection:
            return [dict(row._mapping) for row in connection.execute(query).all()]

    def _reference_query(self, page_ids, entity_ids):
        source_key = m.audit.c.payload["company_source_id"].as_string()
        ranked = select(
            m.audit,
            source_key.label("source_id"),
            func.row_number().over(
                partition_by=source_key,
                order_by=(m.audit.c.timestamp.desc(), m.audit.c.id.desc()),
            ).label("rank"),
        ).where(
            m.audit.c.action.in_(_COMPANY_SOURCE_HISTORY_ACTIONS),
            m.audit.c.entity_id.in_(entity_ids),
            source_key.in_(page_ids),
        ).subquery()
        return select(ranked).where(ranked.c.rank <= 20).order_by(
            ranked.c.source_id, ranked.c.rank
        ).limit(len(page_ids) * 20)

    def test_history_query_matches_legacy_query_and_semantics(self):
        page_ids, entity_ids = self._page_inputs()
        self.assertEqual(
            _COMPANY_SOURCE_HISTORY_ACTIONS,
            (
                "COMPANY_SOURCE_DISCOVERED", "COMPANY_FEED_IMPORT_COMPLETE", "COMPANY_SOURCE_REFRESHED",
                "COMPANY_SOURCE_REFRESH_FAILED", "COMPANY_SOURCE_MIGRATION_REVIEW",
                "COMPANY_SOURCE_MONITORING_REVIEWED",
            ),
        )
        actual = self._rows(_company_source_history_page_query(page_ids, entity_ids))
        reference = self._rows(self._reference_query(page_ids, entity_ids))
        self.assertEqual(actual, reference)
        expected = _expected_history(self.events, set(page_ids), set(entity_ids))
        self.assertEqual(
            [(row["id"], row["source_id"], row["rank"]) for row in actual],
            expected,
        )
        self.assertEqual({row["action"] for row in actual}, set(_COMPANY_SOURCE_HISTORY_ACTIONS))
        self.assertTrue(all(row["entity_id"] in entity_ids for row in actual))
        self.assertTrue(all(row["source_id"] in page_ids for row in actual))
        self.assertNotIn("trap-unrelated", {row["id"] for row in actual})
        self.assertNotIn("trap-entity", {row["id"] for row in actual})
        self.assertNotIn("trap-source", {row["id"] for row in actual})
        self.assertNotIn("event-c-refresh", {row["id"] for row in actual})
        self.assertEqual(
            {source_id: sum(row["source_id"] == source_id for row in actual)
             for source_id in page_ids},
            {SOURCE_A: 20, SOURCE_B: 20},
        )
        for source_id in page_ids:
            ranks = [row["rank"] for row in actual if row["source_id"] == source_id]
            self.assertEqual(ranks, list(range(1, 21)))

    def test_profile_association_and_view_events_remain_profile_scoped(self):
        fixture_page = list_company_source_view_page(self.store, "fixture", limit=2, offset=0)
        other_page = list_company_source_view_page(
            self.store, "other-profile", limit=2, offset=0
        )
        self.assertEqual(
            [row["id"] for row in fixture_page["company_sources"]], [SOURCE_A, SOURCE_B]
        )
        self.assertEqual(
            [row["id"] for row in other_page["company_sources"]], [SOURCE_A, SOURCE_B]
        )
        self.assertEqual(
            {row["id"]: row["profile_company_associated"]
             for row in fixture_page["company_sources"]},
            {SOURCE_A: True, SOURCE_B: False},
        )
        self.assertEqual(
            {row["id"]: row["profile_company_associated"]
             for row in other_page["company_sources"]},
            {SOURCE_A: False, SOURCE_B: True},
        )
        page_ids, entity_ids = self._page_inputs()
        expected_by_source = {}
        for event_id, source_id, _rank in _expected_history(
            self.events, set(page_ids), set(entity_ids)
        ):
            expected_by_source.setdefault(source_id, []).append(event_id)
        for page in (fixture_page, other_page):
            for row in page["company_sources"]:
                self.assertEqual(
                    [event["id"] for event in row["provenance"]["events"]],
                    expected_by_source[row["id"]],
                )

    def test_history_query_plan_uses_existing_index_on_analyzed_sqlite(self):
        page_ids, entity_ids = self._page_inputs()
        query = _company_source_history_page_query(page_ids, entity_ids)
        compiled = query.compile(
            dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}
        )
        sql = str(compiled)
        self.assertNotIn("INDEXED BY", sql.upper())
        with self.store.engine.begin() as connection:
            connection.exec_driver_sql("ANALYZE audit_events")
        with self.store.engine.connect() as connection:
            plan = [tuple(row) for row in connection.exec_driver_sql(
                "EXPLAIN QUERY PLAN " + sql
            ).fetchall()]
        detail = " ".join(str(row[-1]) for row in plan)
        self.assertNotIn("SCAN audit_events", detail)
        self.assertIn("SEARCH audit_events", detail)
        self.assertIn("USING INDEX ix_audit_events_action_entity_timestamp", detail)

    def test_history_query_compiles_for_postgresql_without_sqlite_hints(self):
        page_ids, entity_ids = self._page_inputs()
        query = _company_source_history_page_query(page_ids, entity_ids)
        compiled = query.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        self.assertNotIn("INDEXED BY", sql.upper())
        self.assertIn("company_source_history_actions", sql)
        self.assertIn("row_number() OVER", sql)
        string_params = {
            value for value in compiled.params.values() if isinstance(value, str)
        }
        self.assertTrue(set(_COMPANY_SOURCE_HISTORY_ACTIONS).issubset(string_params))
        sqlite_compiled = query.compile(dialect=sqlite.dialect())
        self.assertNotIn("INDEXED BY", str(sqlite_compiled).upper())
        self.assertLess(len(sqlite_compiled.positiontup), 999)


if __name__ == "__main__":
    unittest.main()
