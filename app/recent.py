from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Video

RECENT_RANGES = ("cap", "all", "today", "month")
RECENT_ORDERS = ("desc", "asc")
RECENT_CAP = 12
RECENT_HARD_MAX = 200


def parse_recent_range(raw: str | None) -> str:
    value = (raw or "").strip().lower()
    return value if value in RECENT_RANGES else "cap"


def parse_recent_order(raw: str | None) -> str:
    value = (raw or "").strip().lower()
    return value if value in RECENT_ORDERS else "desc"


def parse_recent_sub(raw: str | None) -> int | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError:
        return None
    return value if value > 0 else None


def _range_start(range_key: str, current: datetime) -> datetime | None:
    if range_key == "today":
        return current.replace(hour=0, minute=0, second=0, microsecond=0)
    if range_key == "month":
        return current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return None


def list_recent_downloads(
    db: Session,
    *,
    current: datetime | None = None,
    range_key: str = "cap",
    order: str = "desc",
    subscription_id: int | None = None,
) -> list[Video]:
    """Completed downloads only, newest-first by default."""
    when = current or datetime.now()
    range_key = parse_recent_range(range_key)
    order = parse_recent_order(order)

    query = select(Video).where(Video.status == "COMPLETED")
    if subscription_id is not None:
        query = query.where(Video.subscription_id == subscription_id)

    stamp = func.coalesce(Video.completed_at, Video.created_at)
    start = _range_start(range_key, when)
    if start is not None:
        query = query.where(stamp >= start)

    if order == "asc":
        query = query.order_by(stamp.asc(), Video.id.asc())
    else:
        query = query.order_by(stamp.desc(), Video.id.desc())

    if range_key == "cap":
        query = query.limit(RECENT_CAP)
    else:
        query = query.limit(RECENT_HARD_MAX)

    return list(db.scalars(query).all())


def recent_filter_context(
    *,
    range_key: str,
    order: str,
    subscription_id: int | None,
    subscriptions: list,
) -> dict:
    return {
        "range": parse_recent_range(range_key),
        "order": parse_recent_order(order),
        "subscription_id": subscription_id,
        "subscriptions": subscriptions,
        "ranges": [
            ("cap", f"LAST {RECENT_CAP}"),
            ("all", "ALL"),
            ("today", "TODAY"),
            ("month", "THIS MONTH"),
        ],
        "orders": [
            ("desc", "NEWEST"),
            ("asc", "OLDEST"),
        ],
    }
