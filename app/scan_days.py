from __future__ import annotations

import random
from datetime import datetime, timedelta

WEEKDAY_LABELS = (
    (0, "MON"),
    (1, "TUE"),
    (2, "WED"),
    (3, "THU"),
    (4, "FRI"),
    (5, "SAT"),
    (6, "SUN"),
)
ALL_DAYS = frozenset(range(7))
DEFAULT_SCAN_DAYS = "0,1,2,3,4,5,6"


def parse_scan_days(raw: str | None) -> set[int]:
    """Accept '0,2,4', form lists, or blank → every day."""
    if raw is None:
        return set(ALL_DAYS)
    if isinstance(raw, (list, tuple, set)):
        values = []
        for item in raw:
            text = str(item).strip()
            if text:
                values.append(text)
    else:
        text = str(raw).strip()
        if not text:
            return set(ALL_DAYS)
        values = [part.strip() for part in text.replace(";", ",").split(",") if part.strip()]
    days: set[int] = set()
    for part in values:
        try:
            day = int(part)
        except ValueError:
            continue
        if 0 <= day <= 6:
            days.add(day)
    return days or set(ALL_DAYS)


def serialize_scan_days(days: set[int] | None) -> str:
    chosen = parse_scan_days(
        ",".join(str(day) for day in sorted(days)) if days is not None else ""
    )
    return ",".join(str(day) for day in sorted(chosen))


def scan_days_selected(raw: str | None) -> set[int]:
    return parse_scan_days(raw)


def next_scan_at(
    after: datetime,
    *,
    scan_days: str | set[int] | None,
    min_hours: int,
    max_hours: int,
) -> datetime:
    """Random hour delay, then snap forward onto an allowed weekday."""
    low = int(min_hours)
    high = int(max_hours)
    if low > high:
        low, high = high, low
    delay_minutes = random.randint(low * 60, high * 60) if high > 0 or low > 0 else 0
    candidate = after + timedelta(minutes=delay_minutes)
    allowed = parse_scan_days(scan_days)
    if allowed >= ALL_DAYS:
        return candidate
    for _ in range(8):
        if candidate.weekday() in allowed:
            return candidate
        candidate = (candidate + timedelta(days=1)).replace(
            hour=candidate.hour,
            minute=candidate.minute,
            second=candidate.second,
            microsecond=0,
        )
    return candidate
