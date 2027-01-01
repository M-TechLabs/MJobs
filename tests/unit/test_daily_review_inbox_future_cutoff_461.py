"""Focused future-local-day cutoff boundary tests for the daily review inbox (#461)."""

from datetime import date, datetime, timedelta, timezone

import pytest

from apps.api.daily_review_inbox import build_daily_review_batch


def _row(job_id, **values):
    return {
        "id": job_id,
        "title": f"Role {job_id}",
        "company": "Fixture Co",
        "match_rationale": ["Python matches approved evidence"],
        "source_evidence": [{"source": "fixture", "posted_at": "2026-12-14"}],
        "unknowns": [],
        **values,
    }


@pytest.mark.parametrize(("day", "zone", "as_of", "expected_start"), [
    (
        date(2026, 12, 15),
        "UTC",
        datetime(2026, 12, 14, 20, tzinfo=timezone.utc),
        "2026-12-15T00:00:00+00:00",
    ),
    (
        date(2026, 3, 8),
        "America/Chicago",
        datetime(2026, 3, 8, 5, 59, 59, tzinfo=timezone.utc),
        "2026-03-08T06:00:00+00:00",
    ),
])
def test_as_of_before_requested_local_day_clamps_to_empty_non_inverted_window(
        day, zone, as_of, expected_start):
    start = datetime.fromisoformat(expected_start)
    batch = build_daily_review_batch([
        _row("at-local-start", first_matched_at=expected_start),
        _row("later-in-day",
             first_matched_at=(start + timedelta(minutes=1)).isoformat()),
    ], day=day, timezone_name=zone, as_of=as_of)
    assert batch["cutoff_start"] == expected_start
    assert batch["cutoff_end"] == expected_start
    assert batch["items"] == []
    assert batch["has_more"] is False
