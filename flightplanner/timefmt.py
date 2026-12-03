"""Time helpers: parse departure times and show them humanized in US Eastern (Zulu secondary)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def parse_time(value: str | None) -> datetime:
    """ISO time ('2026-11-26T19:00Z', '2026-11-26T14:00-05:00') -> aware UTC datetime. None -> now.
    A naive time is taken as US Eastern, since that is how the pilot thinks about it."""
    if not value:
        return datetime.now(timezone.utc)
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ET)
    return dt.astimezone(timezone.utc)


def et(dt: datetime, with_day: bool = True) -> str:
    """'Thu Nov 26, 2:07 PM EST'."""
    local = dt.astimezone(ET)
    clock = local.strftime("%-I:%M %p %Z")
    return f"{local.strftime('%a %b %-d')}, {clock}" if with_day else clock


def et_z(dt: datetime, with_day: bool = True) -> str:
    """'Thu Nov 26, 2:07 PM EST (1907Z)' – Eastern first, Zulu for ATC/filing."""
    return f"{et(dt, with_day)} ({dt.astimezone(timezone.utc).strftime('%H%MZ')})"


def plus_hours(dt: datetime, hours: float) -> datetime:
    return dt + timedelta(hours=hours)
