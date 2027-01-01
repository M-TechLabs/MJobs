from datetime import date, datetime, timedelta, timezone

import pytest

from apps.api.daily_review_inbox import build_daily_review_batch, record_review_decision


@pytest.mark.parametrize("day,zone", [(date.min, "Asia/Tokyo"), (date.max, "UTC")])
def test_direct_batch_rejects_unrepresentable_window(day, zone):
    with pytest.raises(ValueError):
        build_daily_review_batch([], day=day, timezone_name=zone)


def test_direct_batch_rejects_unrepresentable_clock():
    as_of = datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=14)))
    with pytest.raises(ValueError):
        build_daily_review_batch([], day=date(2026, 1, 1), timezone_name="UTC", as_of=as_of)


def test_bad_stored_event_is_ignored():
    rows = [{"id": "bad", "first_matched_at": "0001-01-01T00:00:00+14:00"}]
    batch = build_daily_review_batch(rows, day=date(2026, 1, 1), timezone_name="UTC")
    assert batch["items"] == []


def test_direct_decision_rejects_unrepresentable_snooze_before_store_access():
    with pytest.raises(ValueError):
        record_review_decision(None, "p", "j", "SNOOZED", "r", snooze_until="9999-12-31T23:59:59-12:00")
