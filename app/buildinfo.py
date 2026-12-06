from __future__ import annotations

import threading
import time

import httpx

from .selfcheck import IMAGE_GIT_SHA, format_git_sha
from .vpn.settings import gateway_base_url

_GATEWAY_CACHE_TTL = 300.0
_GATEWAY_FETCH_TIMEOUT = 1.5

_lock = threading.Lock()
_gateway_sha = ""
_gateway_checked_at = 0.0


def _fetch_gateway_sha() -> str:
    base = gateway_base_url()
    if not base:
        return ""
    paths = ("/status", "/healthz", "/")
    try:
        with httpx.Client(timeout=_GATEWAY_FETCH_TIMEOUT) as client:
            for path in paths:
                try:
                    response = client.get(f"{base}{path}")
                    response.raise_for_status()
                    data = response.json()
                except Exception:
                    continue
                sha = format_git_sha(
                    data.get("git_sha") or data.get("vkget_git_sha") or ""
                )
                if sha:
                    return sha
    except Exception:
        return ""
    return ""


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
    return {
        "app_sha": format_git_sha(IMAGE_GIT_SHA) or "dev",
        "gateway_sha": gateway_git_sha() or "—",
    }
