from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from typing import Annotated

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from .config import settings
from .db import engine, ensure_schema, get_db, wait_for_database
from .models import (
    Subscription,
    Video,
    VpnProfile,
    scan_result_line,
    shown_channel,
    status_label,
)
from .applog import (
    LEVEL_INFO,
    clear_events,
    emit,
    event_payload,
    list_events,
    min_level_for_filter,
    parse_filter_mode,
)
from .catalogue import (
    catalogue_page,
    get_catalogue_per_page,
    parse_per_page,
    set_catalogue_per_page,
)
from .retention import (
    describe_retention,
    get_common_retention_days,
    parse_retention_form,
    set_common_retention_days,
)
from .queue import (
    ACTIVE_STATUSES,
    delete_from_queue,
    download_in_progress,
    is_queue_paused,
    list_queue,
    move_queue_item,
    next_queue_rank,
    pause_item,
    pop_queue_flash,
    promote_for_download,
    queue_batch_front,
    queue_order,
    resume_item,
    retry_now,
    set_queue_flash,
    set_queue_paused,
)
from .buildinfo import footer_context
from .recent import (
    list_recent_downloads,
    parse_recent_order,
    parse_recent_range,
    parse_recent_sub,
    recent_filter_context,
)
from .scan_days import (
    WEEKDAY_LABELS,
    serialize_scan_days,
    scan_days_selected,
)
from .selfcheck import load_selfcheck, run_selfcheck, selfcheck_summary
from .scheduler import (
    prepare_download_share,
    recover_interrupted_downloads,
    resolve_placeholder_titles_for_ids,
    run_one_download,
    scan_subscription,
    schedule_next_scan,
    scheduler_loop,
    get_global_cooldown,
    now
)
from .vpn.manager import manager
from .vpn.profiles import (
    ProfileError,
    create_profile,
    delete_profile,
    serialize_profile,
    update_profile,
)
from .vpn.settings import (
    pop_flash,
    set_fallback_to_direct,
    set_flash,
    set_selected_profile,
    set_vpn_enabled,
)
from .vpn.status import list_profiles, vpn_busy_detail, vpn_dashboard_status
from .vpn.util import format_ago
from .ytdlp import (
    inspect_playlist_flat,
    inspect_url,
    is_playlist_or_channel_url,
    is_usable_channel,
    is_usable_video_title,
    label_from_url,
    normalize_vk_url,
    playlist_pick_items,
    resolve_pick_titles,
    resolve_video_metadata,
    subscription_source_key,
    title_from_entry,
    to_vkvideo,
)

_APP_DIR = Path(__file__).resolve().parent
_VPN_BUSY = "A download is using the VPN tunnel."


async def _run_background():
    await wait_for_database(_init_database)
    await scheduler_loop()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # Yield immediately so /healthz answers while the DB file/schema is still
    # coming up. Blocking here left nothing listening; kubelet liveness failed
    # and Traefik reported "no available server". HTML routes render a 503 page.
    prepare_download_share()
    task = asyncio.create_task(_run_background())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="VKGET", lifespan=_lifespan)
templates = Jinja2Templates(directory=str(_APP_DIR / "templates"))
app.mount("/static", StaticFiles(directory=str(_APP_DIR / "static")), name="static")


@app.exception_handler(SQLAlchemyError)
async def database_error_handler(request: Request, _exc: SQLAlchemyError):
    accept = request.headers.get("accept", "")
    wants_json = "application/json" in accept and "text/html" not in accept
    if wants_json:
        return JSONResponse({"ok": False, "detail": "database unavailable"}, status_code=503)
    return templates.TemplateResponse(
        request=request,
        name="error.html",
        status_code=503,
        context={
            "title": "DATABASE UNAVAILABLE",
            "detail": "Database is not ready. The UI will work once SQLite accepts connections.",
        },
    )


def format_stamp(value: datetime | None) -> str:
    if value is None:
        return "NONE"
    return value.strftime("%d %b, %H:%M")


def format_when(value: datetime | None, current: datetime | None = None) -> str:
    if value is None:
        return "NONE"
    if value <= (current or now()):
        return "NOW"
    return format_stamp(value)


templates.env.filters["stamp"] = format_stamp
templates.env.filters["when"] = format_when
templates.env.filters["vkvideo"] = to_vkvideo
templates.env.tests["usable_title"] = (
    lambda title, video=None: is_usable_video_title(
        title,
        getattr(video, "external_id", "") if video is not None else "",
    )
)
templates.env.globals["get_footer"] = footer_context
templates.env.filters["ago"] = format_ago
templates.env.filters["status"] = status_label
templates.env.filters["channel"] = shown_channel
templates.env.filters["scanline"] = scan_result_line


def _init_database():
    ensure_schema()
    recover_interrupted_downloads()

@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    recent_range: str | None = None,
    recent_order: str | None = None,
    recent_sub: str | None = None,
    db: Session = Depends(get_db),
):
    counts = {
        "subscriptions": db.scalar(select(func.count()).select_from(Subscription)) or 0,
        "queued": db.scalar(
            select(func.count()).select_from(Video).where(
                Video.status.in_(["QUEUED", "FAILED_TEMPORARY", "PAUSED"])
            )
        ) or 0,
        "downloading": db.scalar(
            select(func.count()).select_from(Video).where(Video.status == "DOWNLOADING")
        ) or 0,
        "completed": db.scalar(
            select(func.count()).select_from(Video).where(Video.status == "COMPLETED")
        ) or 0,
    }

    current = now()
    range_key = parse_recent_range(recent_range)
    order_key = parse_recent_order(recent_order)
    sub_filter = parse_recent_sub(recent_sub)
    filter_subs = db.scalars(
        select(Subscription).order_by(Subscription.title.asc(), Subscription.id.asc())
    ).all()
    if sub_filter is not None and not any(row.id == sub_filter for row in filter_subs):
        sub_filter = None
    recent = list_recent_downloads(
        db,
        current=current,
        range_key=range_key,
        order=order_key,
        subscription_id=sub_filter,
    )

    subs = db.scalars(
        select(Subscription).order_by(Subscription.created_at.desc()).limit(8)
    ).all()

    cooldown = get_global_cooldown(db)
    if cooldown and cooldown <= current:
        cooldown = None

    next_scan_sub = db.scalars(
        select(Subscription)
        .where(
            Subscription.enabled.is_(True),
            Subscription.next_scan_at.is_not(None),
        )
        .order_by(Subscription.next_scan_at.asc())
        .limit(1)
    ).first()

    next_download_video = db.scalars(
        select(Video)
        .where(Video.status.in_(["QUEUED", "FAILED_TEMPORARY"]))
        .order_by(*queue_order())
        .limit(1)
    ).first()

    if is_queue_paused(db):
        next_download = {"when": "PAUSED", "title": None}
    elif counts["downloading"]:
        next_download = {"when": "IN PROGRESS", "title": None}
    elif not next_download_video:
        next_download = {"when": "NONE", "title": None}
    else:
        ready_at = next_download_video.next_attempt_at or current
        if cooldown and cooldown > ready_at:
            ready_at = cooldown
        next_download = {
            "when": format_when(ready_at, current),
            "title": next_download_video.display_title(),
        }

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "counts": counts,
            "recent": recent,
            "recent_filters": recent_filter_context(
                range_key=range_key,
                order=order_key,
                subscription_id=sub_filter,
                subscriptions=filter_subs,
            ),
            "subs": subs,
            "next_scan": {
                "when": (
                    format_when(next_scan_sub.next_scan_at, current)
                    if next_scan_sub
                    else "NONE"
                ),
                "title": (
                    next_scan_sub.display_title() if next_scan_sub else None
                ),
                "id": next_scan_sub.id if next_scan_sub else None,
            },
            "next_download": next_download,
            "vpn": vpn_dashboard_status(db, current),
            "system": selfcheck_summary(load_selfcheck(db, live=False)),
        },
    )

@app.get("/subscriptions", response_class=HTMLResponse)
def subscriptions(request: Request, db: Session = Depends(get_db)):
    subs = db.scalars(
        select(Subscription).order_by(Subscription.created_at.desc())
    ).all()

    # /subscriptions
    return templates.TemplateResponse(
        request=request,
        name="subscriptions.html",
        context={
            "subs": subs,
            "common_retention_days": get_common_retention_days(db),
        },
    )


@app.post("/subscriptions/retention")
def update_common_retention(
    retention_days: str = Form(""),
    db: Session = Depends(get_db),
):
    set_common_retention_days(db, parse_retention_form(retention_days))
    return RedirectResponse("/subscriptions", status_code=303)

@app.get("/add", response_class=HTMLResponse)
def add_page(request: Request):
    # /add
    return templates.TemplateResponse(
        request=request,
        name="add.html",
        context={},
    )

def find_subscription_for_url(db: Session, url: str) -> Subscription | None:
    """The subscription already tracking this playlist or channel."""
    key = subscription_source_key(url)
    if not key:
        return None
    exact = db.scalar(select(Subscription).where(Subscription.source_key == key))
    if exact:
        return exact
    for sub in db.scalars(select(Subscription).order_by(Subscription.id.asc())).all():
        if subscription_source_key(sub.source_url or "") == key:
            return sub
    return None


def _already_subscribed(sub: Subscription) -> RedirectResponse:
    return RedirectResponse(
        f"/subscriptions/{sub.id}?already=1",
        status_code=303,
    )


@app.post("/subscriptions")
async def add_subscription(
    url: str = Form(...),
    name: str = Form(""),
    initial_last_n: int = Form(3),
    min_duration_minutes: int = Form(10),
    stop_words: str = Form(""),
    watch_future: str | None = Form(None),
    db: Session = Depends(get_db),
):
    source_url = normalize_vk_url(url)
    if not subscription_source_key(source_url):
        raise HTTPException(400, "Enter a playlist or channel URL")

    existing = find_subscription_for_url(db, source_url)
    if existing:
        return _already_subscribed(existing)

    custom_name = (name or "").strip()
    sub = Subscription(
        source_url=source_url,
        title=(custom_name or label_from_url(source_url))[:500],
        title_is_custom=bool(custom_name),
        initial_last_n=max(initial_last_n, 0),
        watch_future=watch_future == "on",
        min_duration_seconds=max(min_duration_minutes, 0) * 60,
        extra_stop_words=stop_words,
        next_scan_at=datetime.now(),
    )

    db.add(sub)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        with db.no_autoflush:
            existing = find_subscription_for_url(db, source_url)
        if existing:
            return _already_subscribed(existing)
        raise
    db.refresh(sub)

    await scan_subscription(sub.id, initial=True)

    return RedirectResponse(
        f"/subscriptions/{sub.id}",
        status_code=303,
    )

def _one_off_playlist_page(request: Request, *, source_url: str, items: list[dict]):
    return templates.TemplateResponse(
        request=request,
        name="one_off_playlist.html",
        context={
            "source_url": source_url,
            "items": items,
            "entries_json": json.dumps(items, ensure_ascii=False),
            "playlist_title": label_from_url(source_url),
        },
    )


def _queue_one_off_item(db: Session, item: dict) -> Video | None:
    """Create or re-queue one one-off video. None when already downloading."""
    external_id = str(item.get("id") or "").strip()
    if not external_id:
        return None
    video_title = str(item.get("title") or "").strip() or f"Video {external_id}"
    existing = db.scalar(
        select(Video).where(
            Video.source == "vk",
            Video.external_id == external_id,
        )
    )
    if existing:
        if existing.status == "DOWNLOADING":
            return None
        return existing

    video = Video(
        source="vk",
        external_id=external_id,
        webpage_url=str(item.get("webpage_url") or "")[:1000],
        title=video_title[:1000],
        channel=str(item.get("channel") or "_single")[:500],
        duration=item.get("duration"),
        upload_date=item.get("upload_date"),
        status="QUEUED",
        next_attempt_at=datetime.now(),
        queue_rank=next_queue_rank(db),
    )
    db.add(video)
    db.flush()
    return video


@app.post("/one-off")
async def add_one_off(
    request: Request,
    url: str = Form(...),
    db: Session = Depends(get_db),
):
    normalized = normalize_vk_url(url)

    if is_playlist_or_channel_url(normalized):
        try:
            data = await inspect_playlist_flat(normalized)
        except Exception as exc:
            raise HTTPException(400, str(exc))
        items = playlist_pick_items(data, source_url=normalized)
        if not items:
            raise HTTPException(400, "Playlist has no videos")
        return _one_off_playlist_page(
            request,
            source_url=normalized,
            items=items,
        )

    try:
        data = await inspect_url(normalized)
    except Exception as exc:
        raise HTTPException(400, str(exc))

    # Some pasted "video" URLs still expand to a playlist dump.
    entries = data.get("entries") if isinstance(data, dict) else None
    if isinstance(entries, list) and entries and data.get("_type") == "playlist":
        items = playlist_pick_items(data, source_url=normalized)
        if items:
            return _one_off_playlist_page(
                request,
                source_url=normalized,
                items=items,
            )

    external_id = str(data.get("id") or "")
    if not external_id:
        raise HTTPException(400, "Could not determine video ID")

    video_title = title_from_entry(data, external_id)
    if not video_title:
        raw = data.get("title") or data.get("fulltitle") or data.get("alt_title") or ""
        video_title = str(raw).strip() or f"Video {external_id}"

    existing = db.scalar(
        select(Video).where(
            Video.source == "vk",
            Video.external_id == external_id,
        )
    )
    if existing:
        notice_title = existing.display_title() or video_title
        if existing.status == "DOWNLOADING":
            set_queue_flash(db, f"Already downloading: {notice_title}")
            return RedirectResponse("/queue", status_code=303)
        retry_now(db, existing)
        notice = f"Queued: {existing.display_title() or notice_title}"
        set_queue_flash(db, notice)
        emit(LEVEL_INFO, notice, source="queue")
        return RedirectResponse("/queue", status_code=303)

    video = Video(
        source="vk",
        external_id=external_id,
        webpage_url=data.get("webpage_url") or normalized,
        title=video_title[:1000],
        channel=(
            data.get("channel")
            or data.get("uploader")
            or "_single"
        )[:500],
        duration=data.get("duration"),
        upload_date=data.get("upload_date"),
        status="QUEUED",
        next_attempt_at=datetime.now(),
        queue_rank=next_queue_rank(db),
    )

    db.add(video)
    db.commit()
    retry_now(db, video)
    notice = f"Queued: {video.display_title()}"
    set_queue_flash(db, notice)
    emit(LEVEL_INFO, notice, source="queue")

    return RedirectResponse("/queue", status_code=303)


@app.post("/one-off/confirm")
async def confirm_one_off_playlist(
    source_url: str = Form(...),
    entries_json: str = Form(...),
    ids: list[str] = Form(default=[]),
    db: Session = Depends(get_db),
):
    selected = {str(value).strip() for value in ids if str(value).strip()}
    if not selected:
        raise HTTPException(400, "Select at least one video")

    try:
        payload = json.loads(entries_json)
    except json.JSONDecodeError as exc:
        raise HTTPException(400, "Invalid playlist payload") from exc
    if not isinstance(payload, list):
        raise HTTPException(400, "Invalid playlist payload")

    by_id = {}
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        external_id = str(entry.get("id") or "").strip()
        if external_id and external_id in selected and external_id not in by_id:
            by_id[external_id] = entry

    ordered = [by_id[item_id] for item_id in ids if item_id in by_id]
    if not ordered:
        raise HTTPException(400, "Select at least one video")

    ready: list[Video] = []
    skipped_downloading = 0
    for item in ordered:
        video = _queue_one_off_item(db, item)
        if video is None:
            skipped_downloading += 1
            continue
        ready.append(video)

    db.commit()
    queued = queue_batch_front(db, ready)
    if queued == 1:
        message = f"Queued: {ready[0].display_title()}"
    elif queued > 1:
        message = f"Queued {queued} videos from playlist"
    else:
        message = "Nothing queued"
    if skipped_downloading:
        message = f"{message} · {skipped_downloading} already downloading"
    set_queue_flash(db, message)
    emit(LEVEL_INFO, message, source="queue")
    return RedirectResponse("/queue", status_code=303)


@app.post("/api/one-off/titles")
async def api_one_off_titles(payload: dict):
    """Resolve a few playlist-picker names. The page polls until they settle."""
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise HTTPException(400, "Invalid titles payload")
    return await resolve_pick_titles(items)

@app.get("/subscriptions/{sub_id}", response_class=HTMLResponse)
async def subscription_detail(
    sub_id: int,
    request: Request,
    already: str | None = None,
    page: int = 1,
    per_page: str | None = None,
    db: Session = Depends(get_db),
):
    sub = db.get(Subscription, sub_id)
    if not sub:
        raise HTTPException(404)

    chosen = parse_per_page(per_page)
    if chosen is not None:
        set_catalogue_per_page(db, chosen)
        size = chosen
    else:
        size = get_catalogue_per_page(db)

    total = (
        db.scalar(
            select(func.count()).select_from(Video).where(Video.subscription_id == sub_id)
        )
        or 0
    )
    paging = catalogue_page(total, page, size)
    videos = db.scalars(
        select(Video)
        .where(Video.subscription_id == sub_id)
        .order_by(Video.created_at.desc())
        .offset(paging["offset"])
        .limit(paging["per_page"])
    ).all()
    pending_ids = [
        video.id
        for video in videos
        if not is_usable_video_title(video.title, video.external_id)
    ]
    titles_pending = bool(pending_ids)
    if pending_ids:
        asyncio.create_task(resolve_placeholder_titles_for_ids(pending_ids, limit=5))

    return templates.TemplateResponse(
        request=request,
        name="subscription.html",
        context={
            "sub": sub,
            "videos": videos,
            "already": already == "1",
            "titles_pending": titles_pending,
            "paging": paging,
            "weekday_labels": WEEKDAY_LABELS,
            "scan_days": scan_days_selected(sub.scan_days),
            "retention_label": describe_retention(
                sub.retention_days,
                get_common_retention_days(db),
            ),
        },
    )


@app.get("/api/subscriptions/{sub_id}/titles")
def api_subscription_titles(
    sub_id: int,
    page: int = 1,
    per_page: str | None = None,
    db: Session = Depends(get_db),
):
    """Lightweight catalogue titles for the visible page."""
    sub = db.get(Subscription, sub_id)
    if not sub:
        raise HTTPException(404)
    size = parse_per_page(per_page) or get_catalogue_per_page(db)
    total = (
        db.scalar(
            select(func.count()).select_from(Video).where(Video.subscription_id == sub_id)
        )
        or 0
    )
    paging = catalogue_page(total, page, size)
    videos = db.scalars(
        select(Video)
        .where(Video.subscription_id == sub_id)
        .order_by(Video.created_at.desc())
        .offset(paging["offset"])
        .limit(paging["per_page"])
    ).all()
    rows = []
    pending = 0
    for video in videos:
        usable = is_usable_video_title(video.title, video.external_id)
        if not usable:
            pending += 1
        rows.append(
            {
                "id": video.id,
                "title": video.display_title(),
                "pending": not usable,
            }
        )
    return {
        "ok": True,
        "pending": pending,
        "page": paging["page"],
        "per_page": paging["per_page"],
        "videos": rows,
    }

@app.post("/subscriptions/{sub_id}/profile")
def update_subscription_profile(
    sub_id: int,
    name: str = Form(""),
    min_duration_minutes: int = Form(10),
    stop_words: str = Form(""),
    retention_days: str = Form(""),
    scan_days: Annotated[list[str], Form()] = [],
    watch_future: str | None = Form(None),
    enabled: str | None = Form(None),
    db: Session = Depends(get_db),
):
    sub = db.get(Subscription, sub_id)
    if not sub:
        raise HTTPException(404)

    custom_name = (name or "").strip()
    if custom_name:
        sub.title = custom_name[:500]
        sub.title_is_custom = True
    else:
        sub.title = label_from_url(sub.source_url)
        sub.title_is_custom = False

    sub.min_duration_seconds = max(min_duration_minutes, 0) * 60
    sub.extra_stop_words = stop_words
    sub.retention_days = parse_retention_form(retention_days)
    previous_days = serialize_scan_days(scan_days_selected(sub.scan_days))
    sub.scan_days = serialize_scan_days(set(scan_days or []))
    sub.watch_future = watch_future == "on"
    was_enabled = sub.enabled
    sub.enabled = enabled == "on"
    if sub.enabled and (
        not was_enabled
        or previous_days != sub.scan_days
        or sub.next_scan_at is None
    ):
        sub.next_scan_at = schedule_next_scan(now(), scan_days=sub.scan_days)
    if not sub.enabled:
        sub.next_scan_at = None
    db.commit()

    return RedirectResponse(
        f"/subscriptions/{sub_id}",
        status_code=303,
    )

@app.post("/subscriptions/{sub_id}/delete")
def delete_subscription(
    sub_id: int,
    db: Session = Depends(get_db),
):
    sub = db.get(Subscription, sub_id)
    if not sub:
        raise HTTPException(404)

    db.delete(sub)
    db.commit()
    return RedirectResponse("/subscriptions", status_code=303)

@app.post("/subscriptions/{sub_id}/scan")
async def scan_now(sub_id: int, db: Session = Depends(get_db)):
    if not db.get(Subscription, sub_id):
        raise HTTPException(404)
    await scan_subscription(sub_id)
    return RedirectResponse(
        f"/subscriptions/{sub_id}",
        status_code=303,
    )

@app.post("/videos/{video_id}/download")
async def force_download(
    video_id: int,
    db: Session = Depends(get_db),
):
    video = db.get(Video, video_id)
    if not video:
        raise HTTPException(404)

    subscription_id = video.subscription_id
    target = (
        f"/subscriptions/{subscription_id}"
        if subscription_id
        else "/queue"
    )
    if video.status == "DOWNLOADING":
        set_queue_flash(db, f"Already downloading: {video.display_title()}")
        return RedirectResponse(target, status_code=303)
    if not retry_now(db, video):
        set_queue_flash(db, "Already downloading")
        return RedirectResponse(target, status_code=303)

    webpage_url = video.webpage_url
    current_title = video.title
    current_channel = video.channel
    current_date = video.upload_date
    external_id = video.external_id

    meta = await resolve_video_metadata(
        webpage_url,
        title=current_title,
        channel=current_channel,
        upload_date=current_date,
        external_id=external_id,
    )
    video = db.get(Video, video_id)
    if video:
        if is_usable_video_title(meta["title"], external_id):
            video.title = meta["title"][:1000]
        if is_usable_channel(meta["channel"]):
            video.channel = meta["channel"][:500]
        if meta.get("upload_date"):
            video.upload_date = meta["upload_date"]
        db.commit()

    return RedirectResponse(target, status_code=303)

@app.post("/videos/{video_id}/ignore")
def ignore_video(
    video_id: int,
    db: Session = Depends(get_db),
):
    video = db.get(Video, video_id)
    if not video:
        raise HTTPException(404)

    video.status = "IGNORED_MANUAL"
    video.ignore_reason = "manual"
    db.commit()

    target = (
        f"/subscriptions/{video.subscription_id}"
        if video.subscription_id
        else "/queue"
    )
    return RedirectResponse(target, status_code=303)

@app.get("/queue", response_class=HTMLResponse)
def queue(request: Request, db: Session = Depends(get_db)):
    videos = list_queue(db)
    return templates.TemplateResponse(
        request=request,
        name="queue.html",
        context={
            "videos": videos,
            "queue_paused": is_queue_paused(db),
            "download_busy": download_in_progress(db),
            "flash": pop_queue_flash(db),
        },
    )


@app.post("/queue/pause")
def queue_pause(db: Session = Depends(get_db)):
    set_queue_paused(db, True)
    return RedirectResponse("/queue", status_code=303)


@app.post("/queue/resume")
def queue_resume(db: Session = Depends(get_db)):
    set_queue_paused(db, False)
    return RedirectResponse("/queue", status_code=303)


def _queue_refusal(video: Video | None, *, downloading: str) -> str:
    if video and video.status == "DOWNLOADING":
        return downloading
    return "Not in the queue"


@app.post("/queue/videos/{video_id}/up")
def queue_move_up(video_id: int, db: Session = Depends(get_db)):
    video = db.get(Video, video_id)
    if not video or video.status not in ACTIVE_STATUSES:
        set_queue_flash(db, "Not in the queue")
    else:
        move_queue_item(db, video_id, -1)
    return RedirectResponse("/queue", status_code=303)


@app.post("/queue/videos/{video_id}/down")
def queue_move_down(video_id: int, db: Session = Depends(get_db)):
    video = db.get(Video, video_id)
    if not video or video.status not in ACTIVE_STATUSES:
        set_queue_flash(db, "Not in the queue")
    else:
        move_queue_item(db, video_id, 1)
    return RedirectResponse("/queue", status_code=303)


@app.post("/queue/videos/{video_id}/retry")
async def queue_retry_now(video_id: int, db: Session = Depends(get_db)):
    video = db.get(Video, video_id)
    if not video:
        raise HTTPException(404)
    outcome = promote_for_download(db, video)
    if outcome is None:
        set_queue_flash(db, _queue_refusal(video, downloading="Already downloading"))
    elif outcome == "now":
        notice = f"Starting: {video.display_title()}"
        set_queue_flash(db, notice)
        emit(LEVEL_INFO, notice, source="queue")
        asyncio.create_task(run_one_download())
    else:
        notice = f"Next: {video.display_title()}"
        set_queue_flash(db, notice)
        emit(LEVEL_INFO, notice, source="queue")
    return RedirectResponse("/queue", status_code=303)


@app.post("/queue/videos/{video_id}/pause")
def queue_pause_item(video_id: int, db: Session = Depends(get_db)):
    video = db.get(Video, video_id)
    if not video:
        raise HTTPException(404)
    if not pause_item(db, video):
        set_queue_flash(db, _queue_refusal(video, downloading="Already downloading"))
    return RedirectResponse("/queue", status_code=303)


@app.post("/queue/videos/{video_id}/resume")
def queue_resume_item(video_id: int, db: Session = Depends(get_db)):
    video = db.get(Video, video_id)
    if not video:
        raise HTTPException(404)
    if not resume_item(db, video):
        set_queue_flash(db, "Not in the queue")
    return RedirectResponse("/queue", status_code=303)


@app.post("/queue/videos/{video_id}/delete")
def queue_delete_item(video_id: int, db: Session = Depends(get_db)):
    video = db.get(Video, video_id)
    if not video:
        raise HTTPException(404)
    if not delete_from_queue(db, video):
        set_queue_flash(db, _queue_refusal(video, downloading="Already downloading"))
    return RedirectResponse("/queue", status_code=303)


@app.get("/system", response_class=HTMLResponse)
def system_page(request: Request, db: Session = Depends(get_db)):
    report = load_selfcheck(db, fetch_if_needed=True)
    return templates.TemplateResponse(
        request=request,
        name="system.html",
        context={"system": report},
    )


@app.post("/system/check")
def system_check_now(db: Session = Depends(get_db)):
    run_selfcheck(db, refresh_latest=True)
    return RedirectResponse("/system", status_code=303)


@app.get("/api/system")
def api_system(db: Session = Depends(get_db)):
    return load_selfcheck(db, cached_only=True)


@app.get("/logs", response_class=HTMLResponse)
def logs_page(
    request: Request,
    level: str | None = None,
    db: Session = Depends(get_db),
):
    mode = parse_filter_mode(level)
    events = list_events(db, min_level=min_level_for_filter(mode))
    return templates.TemplateResponse(
        request=request,
        name="logs.html",
        context={
            "events": events,
            "level": mode,
            "level_options": [
                ("debug", "DEBUG"),
                ("info", "INFO"),
                ("warnings", "WARNINGS"),
            ],
        },
    )


@app.get("/api/logs")
def api_logs(level: str | None = None, db: Session = Depends(get_db)):
    mode = parse_filter_mode(level)
    events = list_events(db, min_level=min_level_for_filter(mode))
    return {
        "level": mode,
        "events": [event_payload(row) for row in events],
    }


@app.post("/logs/clear")
def logs_clear(level: str = Form("info"), db: Session = Depends(get_db)):
    clear_events(db)
    mode = parse_filter_mode(level)
    return RedirectResponse(f"/logs?level={mode}", status_code=303)

def _form_bool(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


async def _config_from_form(config: str, upload: UploadFile | None) -> str:
    if upload and upload.filename:
        raw = await upload.read()
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("latin-1")
    return config


@app.get("/vpn", response_class=HTMLResponse)
def vpn_page(request: Request, db: Session = Depends(get_db)):
    flash = pop_flash(db)
    return templates.TemplateResponse(
        request=request,
        name="vpn.html",
        context={
            "vpn": vpn_dashboard_status(db),
            "profiles": list_profiles(db),
            "flash": flash,
        },
    )


@app.post("/vpn/enable")
def vpn_enable_form(db: Session = Depends(get_db)):
    set_vpn_enabled(db, True)
    return RedirectResponse("/vpn", status_code=303)


@app.post("/vpn/disable")
async def vpn_disable_form(db: Session = Depends(get_db)):
    busy = vpn_busy_detail()
    if busy:
        set_flash(db, busy)
        return RedirectResponse("/vpn", status_code=303)
    await manager.disconnect(force=True)
    set_vpn_enabled(db, False)
    return RedirectResponse("/vpn", status_code=303)


@app.post("/vpn/fallback")
def vpn_fallback_form(
    enabled: str = Form("off"),
    db: Session = Depends(get_db),
):
    set_fallback_to_direct(db, _form_bool(enabled))
    return RedirectResponse("/vpn", status_code=303)


@app.post("/vpn/disconnect")
async def vpn_disconnect_form(db: Session = Depends(get_db)):
    busy = vpn_busy_detail()
    if busy:
        set_flash(db, busy)
        return RedirectResponse("/vpn", status_code=303)
    await manager.disconnect(force=True)
    return RedirectResponse("/vpn", status_code=303)


@app.get("/vpn/new", response_class=HTMLResponse)
def vpn_new_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="vpn_form.html",
        context={
            "title": "ADD VPN PROFILE",
            "action": "/vpn/profiles",
            "profile": None,
            "error": "",
            "name": "",
            "vpn_type": "wireguard",
            "config": "",
            "enabled": True,
            "is_default": False,
            "fallback_to_direct": True,
        },
    )


@app.post("/vpn/profiles")
async def vpn_create_profile(
    request: Request,
    name: str = Form(""),
    vpn_type: str = Form("openvpn"),
    config: str = Form(""),
    enabled: str = Form("off"),
    is_default: str = Form("off"),
    fallback_to_direct: str = Form("off"),
    upload: UploadFile | None = File(None),
    db: Session = Depends(get_db),
):
    config_text = await _config_from_form(config, upload)
    try:
        create_profile(
            db,
            name=name,
            vpn_type=vpn_type,
            config_text=config_text,
            enabled=_form_bool(enabled),
            is_default=_form_bool(is_default),
            fallback_to_direct=_form_bool(fallback_to_direct),
        )
    except ProfileError as exc:
        return templates.TemplateResponse(
            request=request,
            name="vpn_form.html",
            status_code=400,
            context={
                "title": "ADD VPN PROFILE",
                "action": "/vpn/profiles",
                "profile": None,
                "error": str(exc),
                "name": name,
                "vpn_type": vpn_type,
                "config": config_text,
                "enabled": True,
                "is_default": _form_bool(is_default),
                "fallback_to_direct": _form_bool(fallback_to_direct),
            },
        )
    return RedirectResponse("/vpn", status_code=303)


@app.get("/vpn/profiles/{profile_id}/edit", response_class=HTMLResponse)
def vpn_edit_page(profile_id: int, request: Request, db: Session = Depends(get_db)):
    row = db.get(VpnProfile, profile_id)
    if not row:
        raise HTTPException(404)
    return templates.TemplateResponse(
        request=request,
        name="vpn_form.html",
        context={
            "title": "EDIT VPN PROFILE",
            "action": f"/vpn/profiles/{row.id}",
            "profile": row,
            "error": "",
            "name": row.name,
            "vpn_type": row.vpn_type,
            "config": row.config_text,
            "enabled": row.enabled,
            "is_default": row.is_default,
            "fallback_to_direct": row.fallback_to_direct,
        },
    )


@app.post("/vpn/profiles/{profile_id}")
async def vpn_update_profile(
    profile_id: int,
    request: Request,
    name: str = Form(""),
    vpn_type: str = Form("openvpn"),
    config: str = Form(""),
    enabled: str = Form("off"),
    is_default: str = Form("off"),
    fallback_to_direct: str = Form("off"),
    upload: UploadFile | None = File(None),
    db: Session = Depends(get_db),
):
    row = db.get(VpnProfile, profile_id)
    if not row:
        raise HTTPException(404)
    config_text = await _config_from_form(config, upload)
    try:
        update_profile(
            db,
            row,
            name=name,
            vpn_type=vpn_type,
            config_text=config_text,
            enabled=_form_bool(enabled),
            is_default=_form_bool(is_default),
            fallback_to_direct=_form_bool(fallback_to_direct),
        )
    except ProfileError as exc:
        return templates.TemplateResponse(
            request=request,
            name="vpn_form.html",
            status_code=400,
            context={
                "title": "EDIT VPN PROFILE",
                "action": f"/vpn/profiles/{row.id}",
                "profile": row,
                "error": str(exc),
                "name": name,
                "vpn_type": vpn_type,
                "config": config_text,
                "enabled": _form_bool(enabled),
                "is_default": _form_bool(is_default),
                "fallback_to_direct": _form_bool(fallback_to_direct),
            },
        )
    return RedirectResponse("/vpn", status_code=303)


@app.post("/vpn/profiles/{profile_id}/use")
def vpn_use_profile(profile_id: int, db: Session = Depends(get_db)):
    row = db.get(VpnProfile, profile_id)
    if not row:
        raise HTTPException(404)
    if not row.enabled:
        set_flash(db, "Enable the profile before selecting it.")
        return RedirectResponse("/vpn", status_code=303)
    set_selected_profile(db, row.id)
    return RedirectResponse("/vpn", status_code=303)


@app.post("/vpn/profiles/{profile_id}/delete")
async def vpn_delete_profile(profile_id: int, db: Session = Depends(get_db)):
    row = db.get(VpnProfile, profile_id)
    if not row:
        raise HTTPException(404)
    if row.is_default:
        busy = vpn_busy_detail()
        if busy:
            set_flash(db, busy)
            return RedirectResponse("/vpn", status_code=303)
        await manager.disconnect(force=True)
    delete_profile(db, row)
    return RedirectResponse("/vpn", status_code=303)


@app.post("/vpn/profiles/{profile_id}/test")
async def vpn_test_profile_form(profile_id: int, db: Session = Depends(get_db)):
    result = await _test_profile(profile_id, db)
    if result.get("ok"):
        set_flash(
            db,
            "Test OK — tunnel probed and closed\n"
            f"External IP: {result.get('ip') or '—'}\n"
            f"Country: {result.get('country') or '—'}\n"
            f"Latency: {result.get('latency_ms') or '—'} ms\n"
            "LIVE TUNNEL stays down until a download (or another Test).",
        )
    else:
        set_flash(db, f"Test failed\n{result.get('detail') or 'test failed'}")
    return RedirectResponse("/vpn", status_code=303)


@app.get("/api/vpn/status")
def api_vpn_status(db: Session = Depends(get_db)):
    return vpn_dashboard_status(db)


@app.get("/api/vpn/profiles")
def api_vpn_profiles(db: Session = Depends(get_db)):
    return {"profiles": [serialize_profile(row) for row in list_profiles(db)]}


@app.post("/api/vpn/profiles")
async def api_vpn_create(request: Request, db: Session = Depends(get_db)):
    payload = await request.json()
    try:
        row = create_profile(
            db,
            name=str(payload.get("name") or ""),
            vpn_type=str(payload.get("vpn_type") or payload.get("type") or ""),
            config_text=str(payload.get("config") or ""),
            enabled=bool(payload.get("enabled", True)),
            is_default=bool(payload.get("is_default", False)),
            fallback_to_direct=bool(payload.get("fallback_to_direct", True)),
        )
    except ProfileError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "id": row.id}


@app.get("/api/vpn/profiles/{profile_id}")
def api_vpn_get_profile(profile_id: int, db: Session = Depends(get_db)):
    row = db.get(VpnProfile, profile_id)
    if not row:
        raise HTTPException(404)
    return serialize_profile(row, include_config=True)


@app.post("/api/vpn/profiles/{profile_id}")
async def api_vpn_update(profile_id: int, request: Request, db: Session = Depends(get_db)):
    row = db.get(VpnProfile, profile_id)
    if not row:
        raise HTTPException(404)
    payload = await request.json()
    try:
        update_profile(
            db,
            row,
            name=payload.get("name"),
            vpn_type=payload.get("vpn_type") or payload.get("type"),
            config_text=payload.get("config"),
            enabled=payload.get("enabled"),
            is_default=payload.get("is_default"),
            fallback_to_direct=payload.get("fallback_to_direct"),
        )
    except ProfileError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "id": row.id}


@app.post("/api/vpn/profiles/{profile_id}/delete")
async def api_vpn_delete(profile_id: int, db: Session = Depends(get_db)):
    row = db.get(VpnProfile, profile_id)
    if not row:
        raise HTTPException(404)
    if row.is_default:
        busy = vpn_busy_detail()
        if busy:
            raise HTTPException(409, busy)
        await manager.disconnect(force=True)
    delete_profile(db, row)
    return {"ok": True}


@app.post("/api/vpn/profiles/{profile_id}/test")
async def api_vpn_test(profile_id: int, db: Session = Depends(get_db)):
    return await _test_profile(profile_id, db)


@app.post("/api/vpn/profiles/{profile_id}/connect")
async def api_vpn_connect(profile_id: int, db: Session = Depends(get_db)):
    row = db.get(VpnProfile, profile_id)
    if not row:
        raise HTTPException(404)
    if not row.enabled:
        raise HTTPException(400, "profile is disabled")
    busy = vpn_busy_detail()
    if busy:
        raise HTTPException(409, busy)
    set_selected_profile(db, row.id)
    result = await manager.connect(row, holder="manual")
    if not result.ok:
        raise HTTPException(502, result.detail)
    return {"ok": True}


@app.post("/api/vpn/disconnect")
async def api_vpn_disconnect(db: Session = Depends(get_db)):
    busy = vpn_busy_detail()
    if busy:
        raise HTTPException(409, busy)
    await manager.disconnect(force=True)
    return {"ok": True, "connected": False}


@app.post("/api/vpn/enable")
def api_vpn_enable(db: Session = Depends(get_db)):
    set_vpn_enabled(db, True)
    return {"ok": True, "enabled": True}


@app.post("/api/vpn/disable")
async def api_vpn_disable(db: Session = Depends(get_db)):
    busy = vpn_busy_detail()
    if busy:
        raise HTTPException(409, busy)
    await manager.disconnect(force=True)
    set_vpn_enabled(db, False)
    return {"ok": True, "enabled": False}


async def _test_profile(profile_id: int, db: Session):
    row = db.get(VpnProfile, profile_id)
    if not row:
        raise HTTPException(404)
    busy = vpn_busy_detail()
    if busy:
        return {"ok": False, "detail": busy}
    result = await manager.connect_and_probe(row, holder="test", count_failure=False)
    await manager.disconnect(holder="test", force=True)
    if result.ok and result.geo:
        return {
            "ok": True,
            "ip": result.geo.ip,
            "country": result.geo.country,
            "latency_ms": result.latency_ms,
        }
    return {"ok": False, "detail": result.detail or "test failed"}


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/readyz")
def readyz():
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        raise HTTPException(503, "database unavailable")
    return {"ok": True}
