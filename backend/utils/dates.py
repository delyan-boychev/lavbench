"""Timezone-aware datetime parsing and formatting helpers."""

from __future__ import annotations

import logging
import zoneinfo
from datetime import UTC, datetime, timedelta

logger = logging.getLogger(__name__)


def to_utc(dt: datetime, timezone_str: str = "UTC") -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(zoneinfo.ZoneInfo("UTC")).replace(tzinfo=None)
    tz = zoneinfo.ZoneInfo(timezone_str)
    return dt.replace(tzinfo=tz).astimezone(zoneinfo.ZoneInfo("UTC")).replace(tzinfo=None)


def to_tz_iso(dt: datetime, timezone_str: str = "UTC") -> str:
    """Convert a naive UTC datetime to the given timezone and return ISO string with offset."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=zoneinfo.ZoneInfo("UTC"))
    try:
        timezone = zoneinfo.ZoneInfo(timezone_str)
    except zoneinfo.ZoneInfoNotFoundError:
        logger.warning("Invalid stored timezone %r; serializing in UTC", timezone_str)
        timezone = zoneinfo.ZoneInfo("UTC")
    return dt.astimezone(timezone).isoformat()


def is_valid_timezone(timezone_str: str) -> bool:
    """Return whether a string identifies an installed IANA timezone."""
    try:
        zoneinfo.ZoneInfo(timezone_str)
    except (TypeError, ValueError, zoneinfo.ZoneInfoNotFoundError):
        return False
    return True


def utcnow() -> datetime:
    """Return a naive datetime representing the current UTC time."""
    return datetime.now(UTC).replace(tzinfo=None)


def parse_iso_utc(value: object) -> datetime | None:
    """An RFC 3339 string as a naive UTC datetime; anything else gives None."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).astimezone(UTC).replace(tzinfo=None)
    except ValueError:
        return None


def iso_z(moment: datetime | None) -> str | None:
    """A naive UTC datetime as RFC 3339 with ``Z``; None stays None."""
    return moment.isoformat() + "Z" if moment else None


def _zone(timezone_str: str | None) -> zoneinfo.ZoneInfo:
    try:
        return zoneinfo.ZoneInfo(timezone_str or "UTC")
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return zoneinfo.ZoneInfo("UTC")


def local_day_start_utc(timezone_str: str | None, now: datetime | None = None) -> datetime:
    """Return the latest local midnight in ``timezone_str`` as a naive UTC datetime.

    Daily quotas reset at midnight in the challenge's timezone, not at UTC midnight.
    An unknown timezone falls back to UTC.
    """
    tz = _zone(timezone_str)
    current = (now or utcnow()).replace(tzinfo=UTC).astimezone(tz)
    midnight = current.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(UTC).replace(tzinfo=None)


def next_local_midnight_utc(timezone_str: str | None, now: datetime | None = None) -> datetime:
    """Return the next local midnight in ``timezone_str`` as a naive UTC datetime."""
    tz = _zone(timezone_str)
    current = (now or utcnow()).replace(tzinfo=UTC).astimezone(tz)
    # Adding a calendar day to the local date keeps 23 and 25 hour DST days right
    next_day = current.date() + timedelta(days=1)
    midnight = datetime(next_day.year, next_day.month, next_day.day, tzinfo=tz)
    return midnight.astimezone(UTC).replace(tzinfo=None)
