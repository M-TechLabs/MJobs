from datetime import datetime, timezone

import pytest

from services.notifications.configuration import parse_config
from services.notifications.contract import DeliveryResult, NotificationEvent
from services.notifications.journal import DeliveryJournal
from services.notifications.quiet_hours import QuietHoursPolicy
from services.notifications.runner import run_once


def config_data(tmp_path, **changes):
    return {
        "version": 1, "enabled": True, "profile_id": "fixture", "provider": "ntfy",
        "server_url": "https://notifications.example.test", "topic": "synthetic-topic",
        "state_path": str(tmp_path / "notifications.db"), **changes,
    }


def test_quiet_hours_default_disabled_and_explicit_disable(tmp_path):
    default = parse_config(config_data(tmp_path))
    disabled = parse_config(config_data(tmp_path, quiet_hours={"enabled": False}))

    instant = datetime(2025, 1, 2, 6, tzinfo=timezone.utc)
    assert default.quiet_hours.enabled is False
    assert disabled.quiet_hours.enabled is False
    assert not default.quiet_hours.is_quiet(instant)
    assert not disabled.quiet_hours.is_quiet(instant)


@pytest.mark.parametrize("quiet_hours", [
    {"enabled": True, "time_zone": "No/Such_Zone", "start_local": "22:00", "end_local": "07:00"},
    {"enabled": True, "time_zone": "UTC", "start_local": "24:00", "end_local": "07:00"},
    {"enabled": True, "time_zone": "UTC", "start_local": "22:00", "end_local": "22:00"},
    {"enabled": 0},
    {"enabled": False, "time_zone": "UTC"},
    {"enabled": True, "time_zone": "UTC", "start_local": "22:00", "end_local": "07:00",
     "unexpected": True},
])
def test_invalid_quiet_hours_configuration_is_rejected(tmp_path, quiet_hours):
    with pytest.raises(ValueError, match="NOTIFICATION_CONFIG_INVALID"):
        parse_config(config_data(tmp_path, quiet_hours=quiet_hours))


def test_invalid_quiet_hours_is_rejected_even_when_notifications_are_disabled():
    with pytest.raises(ValueError, match="NOTIFICATION_CONFIG_INVALID"):
        parse_config({
            "version": 1, "enabled": False,
            "quiet_hours": {"enabled": False, "time_zone": "UTC"},
        })


def test_overnight_window_uses_iana_local_time_and_exclusive_end():
    policy = QuietHoursPolicy.from_mapping({
        "enabled": True, "time_zone": "America/Los_Angeles",
        "start_local": "22:00", "end_local": "07:00",
    })

    assert policy.is_quiet(datetime(2025, 1, 2, 6, tzinfo=timezone.utc))
    assert policy.is_quiet(datetime(2025, 1, 2, 14, 59, tzinfo=timezone.utc))
    assert not policy.is_quiet(datetime(2025, 1, 2, 15, tzinfo=timezone.utc))
    assert not policy.is_quiet(datetime(2025, 1, 2, 5, 59, tzinfo=timezone.utc))


def test_quiet_delivery_stays_durable_and_is_claimed_after_restart(tmp_path, monkeypatch):
    raw_config = config_data(tmp_path, quiet_hours={
        "enabled": True, "time_zone": "UTC", "start_local": "22:00", "end_local": "07:00",
    })
    config = parse_config(raw_config)
    event = NotificationEvent(
        "a" * 64, "operation-1", "PREPARE", "COMPLETED",
        "2025-01-02T00:00:00+00:00", 0, "Document preparation completed. Open MJobs for details.",
    )

    def read_page(_store, _profile_id, *, after_id, **_kwargs):
        return ((event,), event.operation_id) if not after_id else ((), "")

    class Provider:
        def __init__(self):
            self.sent = []

        def send(self, value):
            self.sent.append(value)
            return DeliveryResult("DELIVERED", "NOTIFICATION_TEST_SENT")

    monkeypatch.setattr("services.notifications.runner.read_event_page", read_page)
    provider = Provider()
    journal = DeliveryJournal(config, clock=lambda: 1_800_000_000.0)

    quiet_result = run_once(
        None, config, journal, provider,
        clock=lambda: datetime(2025, 1, 2, 23, tzinfo=timezone.utc),
    )
    assert quiet_result == {
        "enabled": True, "queued": 1, "attempted": 0, "outcome": "NOTIFICATION_QUIET_HOURS",
    }
    assert provider.sent == []
    assert journal.status()["counts"] == {"PENDING": 1}

    restarted_config = parse_config(raw_config)
    restarted_journal = DeliveryJournal(restarted_config, clock=lambda: 1_800_000_000.0)
    assert restarted_journal.status()["counts"] == {"PENDING": 1}
    resumed_result = run_once(
        None, restarted_config, restarted_journal, provider,
        clock=lambda: datetime(2025, 1, 3, 7, tzinfo=timezone.utc),
    )
    assert resumed_result == {
        "enabled": True, "queued": 0, "attempted": 1, "outcome": "NOTIFICATION_TEST_SENT",
    }
    assert provider.sent == [event]


def test_repeated_fall_back_hour_remains_quiet_in_iana_zone():
    policy = QuietHoursPolicy.from_mapping({
        "enabled": True, "time_zone": "America/Los_Angeles",
        "start_local": "01:15", "end_local": "01:45",
    })

    # The first instant is in DST, the second is in standard time.
    assert policy.is_quiet(datetime(2025, 11, 2, 8, 30, tzinfo=timezone.utc))
    assert policy.is_quiet(datetime(2025, 11, 2, 9, 30, tzinfo=timezone.utc))
