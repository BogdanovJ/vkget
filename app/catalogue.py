from __future__ import annotations

from .models import AppState

PER_PAGE_KEY = "catalogue_per_page"
DEFAULT_PER_PAGE = 50
ALLOWED_PER_PAGE = (25, 50, 100, 200)


def parse_per_page(raw) -> int | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        value = int(text)
    except (TypeError, ValueError):
        return None
    if value in ALLOWED_PER_PAGE:
        return value
    return None


def get_catalogue_per_page(db) -> int:
    row = db.get(AppState, PER_PAGE_KEY)
    if not row:
        return DEFAULT_PER_PAGE
    return parse_per_page(row.value) or DEFAULT_PER_PAGE


def set_catalogue_per_page(db, per_page: int) -> None:
    value = parse_per_page(per_page) or DEFAULT_PER_PAGE
    row = db.get(AppState, PER_PAGE_KEY)
    if row:
        row.value = str(value)
    else:
        db.add(AppState(key=PER_PAGE_KEY, value=str(value)))
    db.commit()


def catalogue_page(total: int, page: int, per_page: int) -> dict:
    per_page = parse_per_page(per_page) or DEFAULT_PER_PAGE
    total = max(0, int(total or 0))
    pages = max(1, (total + per_page - 1) // per_page) if total else 1
    try:
        page = int(page or 1)
    except (TypeError, ValueError):
        page = 1
    page = min(max(page, 1), pages)
    offset = (page - 1) * per_page
    return {
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "total": total,
        "offset": offset,
        "has_prev": page > 1,
        "has_next": page < pages,
        "prev_page": page - 1,
        "next_page": page + 1,
        "allowed_per_page": list(ALLOWED_PER_PAGE),
    }
