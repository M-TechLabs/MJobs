from datetime import date, datetime, timezone

import pytest
from sqlalchemy import create_engine

from apps.api.daily_review_inbox import (
    build_daily_review_batch,
    read_review_decisions,
    record_review_decision,
)
from packages.persistence import models as m


def _row(job_id, **values):
    return {"id": job_id, "title": f"Role {job_id}", "company": "Fixture Co",
            "match_rationale": ["Python matches approved evidence"],
            "source_evidence": [{"source": "fixture", "posted_at": "2026-12-14"}],
            "unknowns": ["salary not provided"], **values}


def test_daily_cutoff_handles_dst_and_excludes_events_outside_local_day():
    batch = build_daily_review_batch([
        _row("before", first_matched_at="2026-03-08T05:00:00Z"),
        _row("included", first_matched_at="2026-03-08T06:30:00Z"),
        _row("future", attention_at="2026-03-09T05:00:00Z"),
        _row("naive", material_changed_at="2026-03-08T08:00:00"),
    ], day=date(2026, 3, 8), timezone_name="America/Chicago", as_of=datetime(2026, 3, 8, 23, tzinfo=timezone.utc))
    assert batch["cutoff_start"] == "2026-03-08T06:00:00+00:00"
    assert batch["cutoff_end"] == "2026-03-08T23:00:00+00:00"
    assert [item["job_id"] for item in batch["items"]] == ["included"]
    assert batch["items"][0]["kind"] == "NEW_MATCH"


def test_dst_day_end_is_the_next_local_midnight_when_as_of_is_after_the_day():
    # America/Chicago springs forward on 2026-03-08, so that local day is 23 hours long.
    batch = build_daily_review_batch([
        _row("late-in-day", first_matched_at="2026-03-09T04:30:00Z"),
        _row("at-day-end", first_matched_at="2026-03-09T05:00:00Z"),
        _row("morning", first_matched_at="2026-03-08T06:00:00Z"),
    ], day=date(2026, 3, 8), timezone_name="America/Chicago",
       as_of=datetime(2026, 3, 9, 12, tzinfo=timezone.utc))
    assert batch["cutoff_start"] == "2026-03-08T06:00:00+00:00"
    assert batch["cutoff_end"] == "2026-03-09T05:00:00+00:00"
    assert sorted(item["job_id"] for item in batch["items"]) == ["late-in-day", "morning"]


def test_dst_fallback_day_spans_25_hours_and_excludes_next_midnight():
    # America/Chicago falls back on 2026-11-01, so that local day is 25 hours long.
    batch = build_daily_review_batch([
        _row("before-day", first_matched_at="2026-11-01T04:59:59Z"),
        _row("at-start", first_matched_at="2026-11-01T05:00:00Z"),
        _row("after-fallback", first_matched_at="2026-11-02T05:30:00Z"),
        _row("at-end", first_matched_at="2026-11-02T06:00:00Z"),
    ], day=date(2026, 11, 1), timezone_name="America/Chicago",
       as_of=datetime(2026, 11, 2, 12, tzinfo=timezone.utc))
    assert batch["cutoff_start"] == "2026-11-01T05:00:00+00:00"
    assert batch["cutoff_end"] == "2026-11-02T06:00:00+00:00"
    assert sorted(item["job_id"] for item in batch["items"]) == ["after-fallback", "at-start"]


def test_as_of_inside_the_day_truncates_cutoff_end_to_the_current_instant():
    batch = build_daily_review_batch([], day=date(2026, 3, 8), timezone_name="America/Chicago",
                                     as_of=datetime(2026, 3, 8, 23, tzinfo=timezone.utc))
    assert batch["cutoff_end"] == "2026-03-08T23:00:00+00:00"


def test_daily_batch_deduplicates_canonical_jobs_bounds_rows_and_preserves_evidence():
    batch = build_daily_review_batch([
        _row("one", first_matched_at="2026-12-14T10:00:00Z"),
        _row("one", material_changed_at="2026-12-14T11:00:00Z"),
        _row("two", attention_at="2026-12-14T12:00:00Z"),
    ], day=date(2026, 12, 14), timezone_name="UTC", limit=1,
       as_of=datetime(2026, 12, 14, 13, tzinfo=timezone.utc))
    assert len(batch["items"]) == 1
    assert batch["items"][0]["job_id"] == "two"
    assert batch["items"][0]["kind"] == "ATTENTION"
    assert batch["items"][0]["source_evidence"][0]["source"] == "fixture"
    assert batch["items"][0]["unknowns"] == ["salary not provided"]
    assert batch["has_more"] is True


def test_daily_batch_omits_reviewed_and_currently_snoozed_jobs():
    batch = build_daily_review_batch([
        _row("reviewed", attention_at="2026-12-14T10:00:00Z"),
        _row("snoozed", first_matched_at="2026-12-14T11:00:00Z"),
        _row("expired", first_matched_at="2026-12-14T12:00:00Z"),
    ], day=date(2026, 12, 14), timezone_name="UTC",
       decisions={"reviewed": {"status": "REVIEWED"},
                  "snoozed": {"status": "SNOOZED", "snooze_until": "2026-12-15T00:00:00Z"},
                  "expired": {"status": "SNOOZED", "snooze_until": "2026-12-14T11:30:00Z"}},
       as_of=datetime(2026, 12, 14, 13, tzinfo=timezone.utc))
    assert [item["job_id"] for item in batch["items"]] == ["expired"]


@pytest.mark.parametrize("kwargs", [
    {"limit": 0}, {"limit": 101}, {"limit": True}, {"timezone_name": "Mars/Olympus"},
])
def test_daily_batch_rejects_invalid_bounds_and_timezone(kwargs):
    options = {"day": date(2026, 12, 14), "timezone_name": "UTC", **kwargs}
    with pytest.raises(ValueError):
        build_daily_review_batch([], **options)


class _Store:
    def __init__(self, engine):
        self.engine = engine

    def profile(self, profile_id):
        if profile_id != "profile":
            raise LookupError(profile_id)

    def job(self, job_id):
        if job_id != "job":
            raise LookupError(job_id)


def test_review_and_snooze_persist_read_back_idempotently_and_reject_conflicts(tmp_path):
    db_path = tmp_path / "inbox.sqlite"
    engine = create_engine(f"sqlite:///{db_path}")
    m.audit.create(engine)
    store = _Store(engine)
    first = record_review_decision(store, "profile", "job", "SNOOZED", "snooze-1",
                                   snooze_until="2026-12-15T12:00:00-06:00")
    assert first["status"] == "SNOOZED"
    assert first["snooze_until"] == "2026-12-15T18:00:00+00:00"
    assert record_review_decision(store, "profile", "job", "SNOOZED", "snooze-1",
                                  snooze_until="2026-12-15T18:00:00Z") == first
    with pytest.raises(ValueError, match="already used"):
        record_review_decision(store, "profile", "job", "REVIEWED", "snooze-1")
    assert read_review_decisions(store, "profile", ["job"]) == {"job": first}
    reviewed = record_review_decision(store, "profile", "job", "REVIEWED", "review-1")
    assert reviewed["status"] == "REVIEWED"
    assert read_review_decisions(store, "profile", ["job"]) == {"job": reviewed}
    engine.dispose()

    reopened = create_engine(f"sqlite:///{db_path}")
    assert read_review_decisions(_Store(reopened), "profile", ["job"]) == {"job": reviewed}
    reopened.dispose()


@pytest.mark.parametrize("status,snooze,match", [
    ("APPLIED", None, "Unsupported"),
    ("SNOOZED", "2026-12-15T12:00:00", "timezone-aware"),
    ("REVIEWED", "2026-12-15T12:00:00Z", "cannot include"),
    ("SNOOZED", None, "timezone-aware"),
])
def test_invalid_decisions_do_not_write(status, snooze, match, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'invalid.sqlite'}")
    m.audit.create(engine)
    with pytest.raises(ValueError, match=match):
        record_review_decision(_Store(engine), "profile", "job", status, "bad", snooze_until=snooze)
    assert read_review_decisions(_Store(engine), "profile", ["job"]) == {}
    engine.dispose()
