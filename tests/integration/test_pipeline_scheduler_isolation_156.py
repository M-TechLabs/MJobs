"""A corrupt source cadence must not stall the continuous review-only pipeline."""
from copy import deepcopy
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.scheduler import scheduler_tick
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE


class Heartbeat:
    def set(self, key, value, ex):
        pass


@pytest.mark.parametrize("stamp", [
    "9999-12-31T23:59:59+00:00",
    "9999-12-31T23:59:59-01:00",
    "invalid-synthetic-receipt",
    "2026-12-20T00:00:00",
])
def test_saved_search_receipt_overflow_does_not_block_other_sources(tmp_path, stamp):
    store = Store(f"sqlite:///{(tmp_path / 'receipt-overflow.sqlite').as_posix()}")
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(deepcopy(PROFILE))
        sources = {}
        for name in ("broken", "healthy"):
            sources[name] = configure_source(store, name, provider="remotive", jitter_seconds=0)
            save_search_profile(store, {
                "id": name, "profile_id": "fixture", "name": name,
                "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
                "employment_types": [], "source_ids": [sources[name]],
                "scheduler": {"enabled": True, "interval_seconds": 300},
            })
        payload = {"profile_id": "fixture", "source_id": sources["broken"],
                   "scheduled_for": stamp}
        with store.engine.begin() as connection:
            store._audit(connection, "broken", "SEARCH_PROFILE_SCHEDULE_ENQUEUED", payload)
        for _ in range(2):
            tick = scheduler_tick(store, Heartbeat(), at=datetime(2026, 12, 20, tzinfo=timezone.utc))
            assert {"source_id": sources["broken"], "search_profile_id": "broken",
                    "reason": "SEARCH_PROFILE_SCHEDULE_INVALID"} in tick["saved_searches"]["skipped"]
            assert "company_sources" in tick
            store.engine.dispose()
        with store.engine.connect() as connection:
            operations = list(connection.execute(select(m.operations)).mappings())
            receipt = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == "broken",
                m.audit.c.action == "SEARCH_PROFILE_SCHEDULE_ENQUEUED")).scalar_one()
        assert receipt == payload
        assert len(operations) == 1
        assert operations[0]["params"]["source_id"] == sources["healthy"]
        assert operations[0]["kind"] == "DISCOVER"
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("saved_search", [False, True])
@pytest.mark.parametrize("timing", [
    {"last_attempt": "invalid-synthetic-timestamp"},
    {"last_attempt": "9999-12-31T23:59:59+00:00"},
    {"last_attempt": "2026-01-01T00:00:00+00:00", "backoff_until": "invalid-backoff"},
])
def test_invalid_source_isolated_and_repaired_without_duplicate_admission(tmp_path, saved_search, timing):
    url = f"sqlite:///{(tmp_path / 'pipeline.sqlite').as_posix()}"
    store = Store(url)
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(deepcopy(PROFILE))
        sources = {}
        for name in ("broken", "healthy"):
            sources[name] = configure_source(store, name, provider="remotive", jitter_seconds=0)
            save_search_profile(store, {
                "id": name, "profile_id": "fixture", "name": name,
                "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
                "employment_types": [], "source_ids": [sources[name]],
                **({"scheduler": {"enabled": True, "interval_seconds": 300}} if saved_search else {}),
            })
        with store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == sources["broken"]).values(**timing))
        at = datetime(2026, 12, 20, tzinfo=timezone.utc)
        tick = scheduler_tick(store, Heartbeat(), at=at)
        lane = tick["saved_searches"] if saved_search else tick
        assert [row["source_id"] for row in lane["scheduled"]] == [sources["healthy"]]
        assert any(row["source_id"] == sources["broken"]
                   and row["reason"] == "SOURCE_SCHEDULE_INVALID" for row in lane["skipped"])
        assert "company_sources" in tick and "fixture_company_sources" in tick
    finally:
        store.engine.dispose()

    # Reopening models a scheduler restart: bad evidence stays untouched, while
    # healthy durable admission prevents duplicate work. Repair admits only the
    # previously blocked source and never creates an application operation.
    reopened = Store(url)
    try:
        repeat = scheduler_tick(reopened, Heartbeat(), at=at)
        assert repeat["scheduled"] == []
        assert repeat["saved_searches"]["scheduled"] == []
        with reopened.engine.begin() as connection:
            broken = connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == sources["broken"])).mappings().one()
            assert all(broken[key] == value for key, value in timing.items())
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == sources["broken"]).values(last_attempt=None, backoff_until=None))
        repaired = scheduler_tick(reopened, Heartbeat(), at=at)
        lane = repaired["saved_searches"] if saved_search else repaired
        assert [row["source_id"] for row in lane["scheduled"]] == [sources["broken"]]
        with reopened.engine.connect() as connection:
            operations = list(connection.execute(select(m.operations)).mappings())
        assert len(operations) == 2
        assert {row["kind"] for row in operations} == {"DISCOVER"}
        assert {row["state"] for row in operations} == {"QUEUED"}
        assert {row["params"]["source_id"] for row in operations} == set(sources.values())
    finally:
        reopened.engine.dispose()
