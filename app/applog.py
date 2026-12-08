"""Human-friendly activity log for the LOGS UI."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, func, select

from .db import SessionLocal
from .models import LogEvent
from .ytdlp import is_usable_channel

LEVEL_DEBUG = "DEBUG"
LEVEL_INFO = "INFO"
LEVEL_WARN = "WARN"
LEVEL_ERROR = "ERROR"

LEVELS = (LEVEL_DEBUG, LEVEL_INFO, LEVEL_WARN, LEVEL_ERROR)
LEVEL_RANK = {LEVEL_DEBUG: 10, LEVEL_INFO: 20, LEVEL_WARN: 30, LEVEL_ERROR: 40}

# UI filter modes → minimum level included.
FILTER_MODES = {
    "debug": LEVEL_DEBUG,
    "info": LEVEL_INFO,
    "warnings": LEVEL_WARN,
}

MAX_EVENTS = 500
LIST_LIMIT = 200
MESSAGE_MAX = 500


def normalize_level(raw: str | None) -> str:
    text = str(raw or "").strip().upper()
    if text in {"WARNING", "WARNINGS"}:
        return LEVEL_WARN
    if text in LEVEL_RANK:
        return text
    return LEVEL_INFO


def parse_filter_mode(raw: str | None) -> str:
    text = str(raw or "").strip().lower()
    if text in FILTER_MODES:
        return text
    return "info"


def min_level_for_filter(mode: str | None) -> str:
    return FILTER_MODES[parse_filter_mode(mode)]


def _clip(message: str) -> str:
    text = " ".join(str(message or "").split()).strip()
    if len(text) <= MESSAGE_MAX:
        return text
    return text[: MESSAGE_MAX - 3].rstrip() + "..."


def _prune(db) -> None:
    total = db.scalar(select(func.count()).select_from(LogEvent)) or 0
    overflow = int(total) - MAX_EVENTS
    if overflow <= 0:
        return
    old_ids = db.scalars(
        select(LogEvent.id).order_by(LogEvent.id.asc()).limit(overflow)
    ).all()
    if old_ids:
        db.execute(delete(LogEvent).where(LogEvent.id.in_(old_ids)))


def emit(level: str, message: str, *, source: str = "") -> None:
    """Append one activity line and keep the table under MAX_EVENTS."""
    text = _clip(message)
    if not text:
        return
    row = LogEvent(
        created_at=datetime.now(),
        level=normalize_level(level),
        source=(source or "").strip()[:64],
        message=text,
    )
    try:
        with SessionLocal() as db:
            db.add(row)
            db.flush()
            _prune(db)
            db.commit()
    except Exception:
        # Never break downloads/scans because the activity log could not write.
        return


def list_events(
    db,
    *,
    min_level: str = LEVEL_INFO,
    limit: int = LIST_LIMIT,
) -> list[LogEvent]:
    floor = LEVEL_RANK[normalize_level(min_level)]
    allowed = [name for name, rank in LEVEL_RANK.items() if rank >= floor]
    try:
        limit = max(1, min(int(limit), LIST_LIMIT))
    except (TypeError, ValueError):
        limit = LIST_LIMIT
    return list(
        db.scalars(
            select(LogEvent)
            .where(LogEvent.level.in_(allowed))
            .order_by(LogEvent.id.desc())
            .limit(limit)
        ).all()
    )


def clear_events(db) -> int:
    count = db.scalar(select(func.count()).select_from(LogEvent)) or 0
    db.execute(delete(LogEvent))
    db.commit()
    return int(count)


def event_payload(row: LogEvent) -> dict:
    stamp = row.created_at.strftime("%Y-%m-%d %H:%M:%S") if row.created_at else ""
    return {
        "id": row.id,
        "created_at": stamp,
        "level": row.level,
        "source": row.source or "",
        "message": row.message or "",
    }


def download_line(
    *,
    ok: bool,
    title: str,
    channel: str = "",
    detail: str = "",
) -> str:
    shown = (title or "").strip() or "Video"
    channel_bit = ""
    if is_usable_channel(channel):
        channel_bit = f" · {channel.strip()}"
    if ok:
        return f"Downloaded: {shown}{channel_bit}"
    detail_bit = (detail or "").strip()
    if detail_bit:
        return f"Failed: {shown}{channel_bit} — {detail_bit}"
    return f"Failed: {shown}{channel_bit}"
