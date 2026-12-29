"""Timezone-aware scheduling slot calculations."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Iterable
from zoneinfo import ZoneInfo


def local_time(value: str, tz: ZoneInfo) -> datetime:
    """Convert an ISO 8601 timestamp (including trailing Z) to the configured timezone."""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(tz)


def requested_time(value: str, tz: ZoneInfo, *, now: datetime | None = None) -> datetime:
    """Parse an explicit ISO 8601 publication time and verify that it is in the future."""
    current = now or datetime.now(tz)
    slot = datetime.fromisoformat(value)
    if slot.tzinfo is None:
        slot = slot.replace(tzinfo=tz)
    if slot <= current:
        raise ValueError("The requested time has passed. Use a future time.")
    return slot.astimezone(tz)


def free_slots(
    count: int,
    videos: Iterable[dict],
    tz: ZoneInfo,
    *,
    start: date | None = None,
    at_time: time = time(8),
    ignore: Iterable[str] = (),
    now: datetime | None = None,
) -> list[datetime]:
    """Pick one slot per day, in order, skipping past times and days that already have a scheduled video."""
    current = now or datetime.now(tz)
    ignored = set(ignore)
    occupied = {
        local_time(entry["status"]["publishAt"], tz).date()
        for entry in videos
        if entry["id"] not in ignored and entry["status"].get("publishAt")
    }
    day, slots = start or current.date(), []
    while len(slots) < count:
        slot = datetime.combine(day, at_time, tz)
        if slot > current and day not in occupied:
            slots.append(slot)
        day += timedelta(days=1)
    return slots
