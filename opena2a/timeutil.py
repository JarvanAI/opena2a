"""UTC time helpers shared by the catalog and quota modules."""

from __future__ import annotations

from datetime import datetime, timezone


def utc_now(now: datetime | str | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, str):
        dt = datetime.fromisoformat(now.replace('Z', '+00:00'))
    else:
        dt = now
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc(now: datetime | str | None = None) -> str:
    return utc_now(now).strftime('%Y-%m-%dT%H:%M:%SZ')


def from_epoch(value: int | float, *, millis: bool) -> str:
    """Convert a Unix timestamp (seconds, or milliseconds when `millis`) to a UTC Z string."""
    seconds = value / 1000 if millis else value
    return format_utc(datetime.fromtimestamp(seconds, timezone.utc))


def parse_iso(value: str) -> str:
    """Convert an ISO 8601 string to a UTC Z string; a naive value is treated as UTC."""
    if not isinstance(value, str):
        raise ValueError('not_a_string')
    return format_utc(datetime.fromisoformat(value.strip().replace('Z', '+00:00')))
