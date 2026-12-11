"""Calendar periods and UTC timestamps."""

import calendar
import re
from datetime import UTC, datetime


def parse_period(value: object) -> int:
    """Parse a calendar period and return its length in months."""
    match = re.fullmatch(r"([0-9]+)([ym])", value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("expected a calendar period such as '1y' or '12m'")
    amount = int(match[1])
    return amount * 12 if match[2] == "y" else amount


def as_utc(value: datetime) -> datetime:
    """Normalize an aware datetime to UTC."""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("expected a timezone-aware datetime")
    return value.astimezone(UTC)


def add_months(value: datetime, months: int) -> datetime:
    """Add calendar months, clamping the day to the target month's end."""
    value = as_utc(value)
    year, month = divmod(value.year * 12 + value.month - 1 + months, 12)
    month += 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def timestamp(value: datetime) -> str:
    """Serialize a UTC datetime with a fixed width for SQLite ordering."""
    return as_utc(value).isoformat(timespec="microseconds")


def read_timestamp(value: str | None) -> datetime | None:
    """Read a nullable SQLite timestamp."""
    return as_utc(datetime.fromisoformat(value)) if value is not None else None
