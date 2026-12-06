from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone

import httpx

from .selfcheck import IMAGE_GIT_SHA, IMAGE_YTDLP_VERSION, format_git_sha
from .vpn.settings import gateway_base_url
from .vpn.util import format_ago

IMAGE_BUILT_AT = os.getenv("VKGET_BUILT_AT", "")
_STARTED_AT = datetime.now(timezone.utc).replace(tzinfo=None)

# Re-exported for tests that patch module attributes.
__all__ = ["footer_context", "gateway_git_sha", "IMAGE_BUILT_AT"]
_GATEWAY_CACHE_TTL = 300.0

_lock = threading.Lock()
_gateway_sha = ""
_gateway_checked_at = 0.0


def _parse_built_at(raw: str | None) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        # GitHub commit timestamps are usually "...+00:00" / "...Z".
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _fetch_gateway_sha() -> str:
    base = gateway_base_url()
    if not base:
        return ""
    try:
        with httpx.Client(timeout=0.25) as client:
            response = client.get(f"{base}/status")
            response.raise_for_status()
            data = response.json()
    except Exception:
        return ""
    return format_git_sha(data.get("git_sha") or data.get("vkget_git_sha") or "")


def gateway_git_sha(*, force: bool = False) -> str:
    global _gateway_sha, _gateway_checked_at
    now = time.monotonic()
    with _lock:
        if (
            not force
            and _gateway_checked_at
            and (now - _gateway_checked_at) < _GATEWAY_CACHE_TTL
        ):
            return _gateway_sha
        sha = _fetch_gateway_sha()
        # Keep the last known SHA if the gateway is briefly unreachable.
        if sha:
            _gateway_sha = sha
        _gateway_checked_at = now
        return _gateway_sha


def footer_context() -> dict:
    app_sha = format_git_sha(IMAGE_GIT_SHA) or "dev"
    gateway_sha = gateway_git_sha() or "—"
    built_at = _parse_built_at(IMAGE_BUILT_AT)
    return {
        "app_sha": app_sha,
        "gateway_sha": gateway_sha,
        "ytdlp": (IMAGE_YTDLP_VERSION or "").strip(),
        "built_at": built_at,
        "built_ago": format_ago(built_at) if built_at else "",
        "started_at": _STARTED_AT,
        "up_ago": format_ago(_STARTED_AT),
    }
