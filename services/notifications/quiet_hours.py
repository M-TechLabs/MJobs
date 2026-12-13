"""Optional local-wall-clock quiet hours for ordinary notification delivery."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_LOCAL_TIME = re.compile(r"^[0-2][0-9]:[0-5][0-9]$")


@dataclass(frozen=True)
class QuietHoursPolicy:
    enabled: bool = False
    time_zone: str = ""
    start_local: str = ""
    end_local: str = ""

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise ValueError("Quiet hours enabled must be boolean")
        if not self.enabled:
            if any(value != "" for value in (self.time_zone, self.start_local, self.end_local)):
                raise ValueError("Disabled quiet hours cannot include a window")
            return
        if (not isinstance(self.time_zone, str) or not self.time_zone
                or len(self.time_zone) > 128 or any(ord(char) < 32 for char in self.time_zone)):
            raise ValueError("Quiet hours time_zone must be a bounded IANA key")
        try:
            ZoneInfo(self.time_zone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Quiet hours time_zone must be an available IANA key") from None
        for field_name, value in (("start_local", self.start_local), ("end_local", self.end_local)):
            if not isinstance(value, str) or not _LOCAL_TIME.fullmatch(value):
                raise ValueError(f"Quiet hours {field_name} must use HH:MM")
            if int(value[:2]) > 23:
                raise ValueError(f"Quiet hours {field_name} must use HH:MM")
        if self.start_local == self.end_local:
            raise ValueError("Quiet hours start and end must differ")

    @classmethod
    def from_mapping(cls, value):
        if not isinstance(value, dict):
            raise ValueError("Quiet hours configuration must be an object")
        if (set(value) == {"enabled"} and type(value["enabled"]) is bool
                and value["enabled"] is False):
            return cls()
        if set(value) != {"enabled", "time_zone", "start_local", "end_local"}:
            raise ValueError("Quiet hours configuration has an invalid shape")
        return cls(**value)

    def is_quiet(self, instant: datetime) -> bool:
        if not self.enabled:
            return False
        if (not isinstance(instant, datetime) or instant.tzinfo is None
                or instant.utcoffset() is None):
            raise ValueError("Quiet hours evaluation requires a timezone-aware instant")
        local_time = instant.astimezone(ZoneInfo(self.time_zone)).time().replace(tzinfo=None)
        start = time.fromisoformat(self.start_local)
        end = time.fromisoformat(self.end_local)
        if start < end:
            return start <= local_time < end
        return local_time >= start or local_time < end
