"""90-day window splitting for Clover time-ranged endpoints.

Clover caps historical filters (orders, payments) at ~90-day windows.
split_window() breaks an arbitrary date range into ≤90-day chunks so that
tools transparently support queries spanning multiple months or years.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

MAX_REPORT_DAYS = 3660
_EPOCH = date(1970, 1, 1)
_DAY_MS = 86_400_000


def parse_date(value: str, param_name: str) -> date:
    """Accept only the advertised calendar-date format, not week dates."""
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except ValueError:
        pass
    raise ValueError(f"{param_name} must be an ISO-8601 date (YYYY-MM-DD)")


def date_bounds(date_from: str | None, date_to: str | None) -> tuple[date, date]:
    today = datetime.now(UTC).date()
    start = parse_date(date_from, "date_from") if date_from is not None else today
    end = parse_date(date_to, "date_to") if date_to is not None else today
    if start > end:
        raise ValueError(f"date_from ({start}) must be ≤ date_to ({end})")
    if (end - start).days >= MAX_REPORT_DAYS:
        raise ValueError(f"Query at most {MAX_REPORT_DAYS} days at a time. Split the date range.")
    return start, end


def split_window(
    date_from: date,
    date_to: date,
    max_days: int = 90,
) -> list[tuple[date, date]]:
    """Split [date_from, date_to] into chunks of at most max_days each.

    Returns a list of (start, end) pairs that together cover the full range.
    """
    if date_from > date_to:
        raise ValueError(f"date_from ({date_from}) must be ≤ date_to ({date_to})")
    if max_days < 1:
        raise ValueError("max_days must be positive")

    chunks: list[tuple[date, date]] = []
    cursor = date_from
    while True:
        chunk_end = cursor + timedelta(days=min(max_days - 1, (date_to - cursor).days))
        chunks.append((cursor, chunk_end))
        if chunk_end == date_to:
            return chunks
        cursor = chunk_end + timedelta(days=1)


def date_to_ms(d: date, end_of_day: bool = False) -> int:
    """Convert a date to a Unix timestamp in milliseconds (UTC midnight).

    If end_of_day=True, return the last millisecond of that day (23:59:59.999 UTC).
    Clover time filters use millisecond epoch timestamps.
    """
    return (d - _EPOCH).days * _DAY_MS + (_DAY_MS - 1 if end_of_day else 0)
