#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ovpn import sanitize_ovpn
from wg import sanitize_wireguard


LISTEN_HOST = os.getenv("VPN_GATEWAY_LISTEN", "0.0.0.0")
LISTEN_PORT = int(os.getenv("VPN_GATEWAY_PORT", "8081"))
CONNECT_TIMEOUT = int(os.getenv("VPN_CONNECT_TIMEOUT", "15"))
OPENVPN_BIN = os.getenv("OPENVPN_BIN", "openvpn")
WG_QUICK_BIN = os.getenv("WG_QUICK_BIN", "wg-quick")
DEBUG = os.getenv("VPN_GATEWAY_DEBUG", "").strip().lower() in {"1", "true", "yes"}
GIT_SHA = (os.getenv("VKGET_GIT_SHA") or "").strip()
# Keep cluster CIDRs on the pod network after replacing the default route via wg0.
PRESERVE_CIDRS = [
    part.strip()
    for part in os.getenv("VPN_PRESERVE_CIDRS", "10.42.0.0/16,10.43.0.0/16").split(",")
    if part.strip()
]

VALID_HOLDERS = frozenset({"download", "test", "manual"})

_lock = threading.RLock()
_state = {
    "connected": False,
    "type": None,
    "endpoint_ip": None,
    "detail": "disconnected",
    "workdir": None,
    "proc": None,
    "iface": None,
    "wg_endpoint_route": None,
    "wg_saved_default": None,
    "holder": None,
}


def _log(message: str) -> None:
    print(f"vpn-gateway: {message}", flush=True)


def write_http_body(write, body: bytes) -> bool:
    try:
        write(body)
        return True
    except (BrokenPipeError, ConnectionResetError) as exc:
        _log(f"client disconnected before response write: {type(exc).__name__}")
        return False


def _terminate(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _wg_down(workdir: str | None) -> None:
    if not workdir:
        return
    conf = Path(workdir) / "wg0.conf"
    if not conf.exists():
        return
    try:
        subprocess.run(
            [WG_QUICK_BIN, "down", str(conf)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return


def _ip_run(args: list[str]) -> None:
    result = subprocess.run(
        ["ip", *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "ip failed").strip()[-200:]
        raise RuntimeError(detail or "ip failed")


def _parse_route_via_dev(stdout: str) -> tuple[str | None, str | None]:
    # Only the first line: `ip route get` appends a "cache" line.
    line = (stdout or "").splitlines()[0] if (stdout or "").strip() else ""
    parts = line.split()
    via = parts[parts.index("via") + 1] if "via" in parts else None
    dev = parts[parts.index("dev") + 1] if "dev" in parts else None
    if dev in {"lo"} or (dev and dev.startswith("wg")):
        return via, None
    return via, dev


def _ip_cmd(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["ip", *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )


def _cni_gateway_for_dev(dev: str) -> str | None:
    """Guess the CNI gateway as the .1 of the interface's IPv4 prefix."""
    result = _ip_cmd("-4", "-o", "addr", "show", "dev", dev)
    for line in (result.stdout or "").splitlines():
        parts = line.split()
        if "inet" not in parts:
            continue
        addr = parts[parts.index("inet") + 1]
        if "/" not in addr:
            continue
        ip, _, prefix = addr.partition("/")
        try:
            prefix_len = int(prefix)
        except ValueError:
            continue
        if prefix_len < 8 or prefix_len > 30:
            continue
        octets = ip.split(".")
        if len(octets) != 4:
            continue
        octets[-1] = "1"
        return ".".join(octets)
    return None


def _route_to_host(host: str) -> tuple[str | None, str | None]:
    """Resolve the underlay path to the WireGuard endpoint / internet."""
    result = _ip_cmd("-4", "route", "get", host)
    if result.returncode == 0:
        via, dev = _parse_route_via_dev(result.stdout)
        if dev:
            return via, dev
    result = _ip_cmd("-4", "route", "show", "default")
    via, dev = _parse_route_via_dev(result.stdout)
    if dev:
        return via, dev
    # After a failed session, default via wg0 may be gone. Recover from any
    # remaining underlay route or the primary non-loopback IPv4 interface.
    result = _ip_cmd("-4", "route", "show")
    for line in (result.stdout or "").splitlines():
        via, dev = _parse_route_via_dev(line)
        if dev and via:
            return via, dev
    result = _ip_cmd("-4", "-o", "addr", "show", "up")
    for line in (result.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        dev = parts[1]
        if dev == "lo" or dev.startswith("wg"):
            continue
        via = _cni_gateway_for_dev(dev)
        return via, dev
    return None, None


def _parse_wg_peer(config: str) -> tuple[str | None, list[str]]:
    endpoint = None
    allowed: list[str] = []
    for raw in config.splitlines():
        line = raw.strip()
        if not line or "=" not in line:
            continue
        key, value = line.split("=", 1)
        name = key.strip().lower()
        val = value.strip()
        if name == "endpoint":
            endpoint = val
        elif name == "allowedips":
            allowed = [part.strip() for part in val.split(",") if part.strip()]
    return endpoint, allowed


def _endpoint_host(endpoint: str) -> str:
    host = endpoint.rsplit(":", 1)[0]
    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


def _is_ipv4_host(host: str) -> bool:
    parts = host.split(".")
    if len(parts) != 4:
        return False
    try:
        return all(0 <= int(part) <= 255 for part in parts)
    except ValueError:
        return False


def _wg_apply_routes(config: str) -> tuple[str | None, tuple[str | None, str | None] | None]:
    """Install AllowedIPs via wg0 without wg-quick fwmark/sysctl.

    Returns (endpoint_/32_route, saved_default) so disconnect can restore the
    underlay default that we replace with `default dev wg0`.
    """
    endpoint, allowed = _parse_wg_peer(config)
    if not endpoint or not allowed:
        raise RuntimeError("WireGuard config missing Endpoint or AllowedIPs")

    host = _endpoint_host(endpoint)
    via = dev = None
    if _is_ipv4_host(host):
        via, dev = _route_to_host(host)
    if not dev:
        via, dev = _route_to_host("1.1.1.1")
    if not dev:
        raise RuntimeError("no underlay IPv4 route before WireGuard")
    if _is_ipv4_host(host) and not via:
        via = _cni_gateway_for_dev(dev)
    if _is_ipv4_host(host) and not via:
        raise RuntimeError(f"no underlay gateway on {dev} before WireGuard")

    saved_default = _parse_route_via_dev(_ip_cmd("-4", "route", "show", "default").stdout)
    if not saved_default[1]:
        saved_default = (via, dev)

    endpoint_route = None
    if _is_ipv4_host(host):
        endpoint_route = f"{host}/32"
        _ip_run(["-4", "route", "replace", endpoint_route, "via", via, "dev", dev])
        for cidr in PRESERVE_CIDRS:
            _ip_run(["-4", "route", "replace", cidr, "via", via, "dev", dev])

    for cidr in allowed:
        if cidr == "0.0.0.0/0":
            _ip_run(["-4", "route", "replace", "default", "dev", "wg0"])
        elif cidr == "::/0":
            subprocess.run(
                ["ip", "-6", "route", "replace", "default", "dev", "wg0"],
                capture_output=True,
                check=False,
                timeout=5,
            )
        elif ":" in cidr:
            subprocess.run(
                ["ip", "-6", "route", "replace", cidr, "dev", "wg0"],
                capture_output=True,
                check=False,
                timeout=5,
            )
        else:
            _ip_run(["-4", "route", "replace", cidr, "dev", "wg0"])
    return endpoint_route, saved_default


def _wg_clear_endpoint_route(route: str | None) -> None:
    if not route:
        return
    subprocess.run(
        ["ip", "-4", "route", "del", route],
        capture_output=True,
        check=False,
        timeout=5,
    )


def _wg_restore_default(saved: tuple[str | None, str | None] | None) -> None:
    if not saved:
        return
    via, dev = saved
    if not dev:
        return
    try:
        if via:
            _ip_run(["-4", "route", "replace", "default", "via", via, "dev", dev])
        else:
            _ip_run(["-4", "route", "replace", "default", "dev", dev])
    except RuntimeError as exc:
        _log(f"failed to restore underlay default route: {exc}")


def _cleanup_locked() -> None:
    proc = _state.get("proc")
    workdir = _state.get("workdir")
    vpn_type = _state.get("type")
    endpoint_route = _state.get("wg_endpoint_route")
    saved_default = _state.get("wg_saved_default")
    _terminate(proc)
    if vpn_type == "wireguard":
        _wg_down(workdir)
        # wg0 is gone; put the cluster default back or the next connect has no underlay.
        _wg_restore_default(saved_default)
        _wg_clear_endpoint_route(endpoint_route)
    if workdir:
        shutil.rmtree(workdir, ignore_errors=True)
    _state.update({
        "connected": False,
        "type": None,
        "endpoint_ip": None,
        "detail": "disconnected",
        "workdir": None,
        "proc": None,
        "iface": None,
        "wg_endpoint_route": None,
        "wg_saved_default": None,
        "holder": None,
    })


def _normalize_holder(value) -> str:
    holder = str(value or "manual").strip().lower()
    if holder not in VALID_HOLDERS:
        return "manual"
    return holder


def disconnect(payload: dict | None = None) -> tuple[int, dict]:
    payload = payload or {}
    force = bool(payload.get("force"))
    requested = payload.get("holder")
    with _lock:
        current = _state.get("holder")
        was_connected = bool(_state.get("connected") or _state.get("proc") or _state.get("workdir"))
        if (
            was_connected
            and current == "download"
            and not force
            and requested not in {None, "download"}
        ):
            return 409, {
                "ok": False,
                "connected": True,
                "holder": current,
                "detail": "a download holds the VPN tunnel",
            }
        _cleanup_locked()
    if was_connected:
        _log("disconnected")
    return 200, {"ok": True, "connected": False, "holder": None}


def _wait_for_openvpn(proc: subprocess.Popen, timeout: int) -> tuple[bool, str]:
    deadline = time.time() + timeout
    lines: list[str] = []
    while time.time() < deadline:
        if proc.poll() is not None:
            rest = ""
            if proc.stdout:
                rest = proc.stdout.read() or ""
            lines.append(rest)
            return False, "OpenVPN failed: " + " | ".join(
                line.strip() for line in "".join(lines).splitlines() if line.strip()
            )[-400:]
        line = proc.stdout.readline() if proc.stdout else ""
        if not line:
            time.sleep(0.1)
            continue
        lines.append(line)
        if DEBUG:
            _log(line.rstrip())
        if "Initialization Sequence Completed" in line:
            return True, "connected"
        lower = line.lower()
        if "tls handshake failed" in lower or "tls-error" in lower:
            _terminate(proc)
            return False, "OpenVPN failed: TLS handshake timeout"
        if "auth_failed" in lower or "auth failed" in lower:
            _terminate(proc)
            return False, "OpenVPN failed: authentication failed"
    _terminate(proc)
    return False, "OpenVPN failed: connect timed out"


def _connect_openvpn(payload: dict) -> tuple[int, dict]:
    config = payload.get("config") or ""
    username = str(payload.get("username") or "")
    password = str(payload.get("password") or "")
    try:
        sanitized = sanitize_ovpn(config)
    except ValueError as exc:
        return 400, {"ok": False, "detail": str(exc)}

    workdir = tempfile.mkdtemp(prefix="vkget-ovpn-")
    os.chmod(workdir, 0o700)
    config_path = Path(workdir) / "client.ovpn"
    config_path.write_text(sanitized, encoding="utf-8")
    os.chmod(config_path, 0o600)

    args = [
        OPENVPN_BIN,
        "--config", str(config_path),
        "--verb", "4" if DEBUG else "1",
        "--connect-timeout", str(CONNECT_TIMEOUT),
        "--auth-nocache",
        "--script-security", "1",
    ]
    if "auth-user-pass" in sanitized:
        auth_path = Path(workdir) / "auth"
        auth_path.write_text(f"{username}\n{password}\n", encoding="utf-8")
        os.chmod(auth_path, 0o600)
        args += ["--auth-user-pass", str(auth_path)]

    holder = _normalize_holder(payload.get("holder"))
    _log(f"connecting profile type=openvpn holder={holder}")
    try:
        proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=workdir,
        )
    except OSError as exc:
        shutil.rmtree(workdir, ignore_errors=True)
        return 500, {"ok": False, "detail": f"failed to start OpenVPN: {exc}"}

    with _lock:
        _state.update({
            "connected": False,
            "type": "openvpn",
            "endpoint_ip": payload.get("endpoint_ip"),
            "detail": "connecting",
            "workdir": workdir,
            "proc": proc,
            "iface": None,
            "holder": holder,
        })

    ok, detail = _wait_for_openvpn(proc, CONNECT_TIMEOUT)
    if not ok:
        with _lock:
            _cleanup_locked()
        _log(detail)
        return 502, {"ok": False, "detail": detail}
    with _lock:
        _state.update({
            "connected": True,
            "type": "openvpn",
            "endpoint_ip": payload.get("endpoint_ip"),
            "detail": "connected",
            "workdir": workdir,
            "proc": proc,
            "iface": None,
            "holder": holder,
        })
    _log("OpenVPN connected")
    _log("SOCKS routing ready")
    return 200, {"ok": True, "connected": True, "type": "openvpn", "holder": holder}


def _connect_wireguard(payload: dict) -> tuple[int, dict]:
    config = payload.get("config") or ""
    try:
        sanitized = sanitize_wireguard(config)
    except ValueError as exc:
        return 400, {"ok": False, "detail": str(exc)}

    workdir = tempfile.mkdtemp(prefix="vkget-wg-")
    os.chmod(workdir, 0o700)
    config_path = Path(workdir) / "wg0.conf"
    config_path.write_text(sanitized, encoding="utf-8")
    os.chmod(config_path, 0o600)

    holder = _normalize_holder(payload.get("holder"))
    _log(f"connecting profile type=wireguard holder={holder}")
    with _lock:
        _state.update({
            "connected": False,
            "type": "wireguard",
            "endpoint_ip": payload.get("endpoint_ip"),
            "detail": "connecting",
            "workdir": workdir,
            "proc": None,
            "iface": "wg0",
            "wg_endpoint_route": None,
            "holder": holder,
        })
    try:
        result = subprocess.run(
            [WG_QUICK_BIN, "up", str(config_path)],
            capture_output=True,
            text=True,
            timeout=CONNECT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        with _lock:
            _cleanup_locked()
        detail = f"WireGuard failed: {exc}"
        _log(detail)
        return 502, {"ok": False, "detail": detail}
    if result.returncode != 0:
        with _lock:
            _cleanup_locked()
        detail = "WireGuard failed: " + (
            (result.stderr or result.stdout or "wg-quick up failed").strip()[-400:]
        )
        _log(detail)
        return 502, {"ok": False, "detail": detail}

    show = subprocess.run(
        ["wg", "show", "wg0"],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    if show.returncode != 0:
        with _lock:
            _cleanup_locked()
        detail = "WireGuard failed: interface was not created"
        _log(detail)
        return 502, {"ok": False, "detail": detail}

    try:
        endpoint_route, saved_default = _wg_apply_routes(sanitized)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        with _lock:
            _cleanup_locked()
        detail = f"WireGuard failed: route setup: {exc}"
        _log(detail)
        return 502, {"ok": False, "detail": detail}

    with _lock:
        _state.update({
            "connected": True,
            "type": "wireguard",
            "endpoint_ip": payload.get("endpoint_ip"),
            "detail": "connected",
            "workdir": workdir,
            "proc": None,
            "iface": "wg0",
            "wg_endpoint_route": endpoint_route,
            "wg_saved_default": saved_default,
            "holder": holder,
        })
    _log("WireGuard connected")
    _log("SOCKS routing ready")
    return 200, {"ok": True, "connected": True, "type": "wireguard", "holder": holder}


def connect_request(payload: dict) -> tuple[int, dict]:
    """Replace the tunnel. The lock covers disconnect and connect together.

    A failure clears proc, workdir, and connected so the next call is not stuck.
    """
    with _lock:
        try:
            _cleanup_locked()
            return connect(payload)
        except Exception as exc:
            _cleanup_locked()
            detail = f"{type(exc).__name__}: {exc}"
            _log(f"connect failed: {detail}")
            return 500, {"ok": False, "detail": detail, "connected": False}


def connect(payload: dict) -> tuple[int, dict]:
    vpn_type = str(payload.get("type") or "openvpn").strip().lower()
    if vpn_type in {"wg", "wireguard"}:
        vpn_type = "wireguard"
    elif vpn_type in {"ovpn", "openvpn"}:
        vpn_type = "openvpn"
    else:
        return 400, {"ok": False, "detail": "type must be openvpn or wireguard"}
    if vpn_type == "wireguard":
        return _connect_wireguard(payload)
    return _connect_openvpn(payload)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        _log(fmt % args)

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            write_http_body(self.wfile.write, body)
        except (BrokenPipeError, ConnectionResetError) as exc:
            _log(f"client disconnected before response write: {type(exc).__name__}")

    def do_GET(self):
        if self.path in {"/healthz", "/"}:
            self._send(200, {"ok": True, "git_sha": GIT_SHA})
            return
        if self.path == "/status":
            with _lock:
                proc = _state.get("proc")
                connected = bool(_state["connected"])
                if proc is not None:
                    connected = connected and proc.poll() is None
                holder = _state.get("holder") if connected else None
                payload = {
                    "connected": connected,
                    "holder": holder,
                    "type": _state["type"] if connected else None,
                    "protocol": _state["type"] if connected else None,
                    "endpoint_ip": _state["endpoint_ip"] if connected else None,
                    "detail": _state["detail"] if connected else "disconnected",
                    "git_sha": GIT_SHA,
                }
            self._send(200, payload)
            return
        self._send(404, {"ok": False, "detail": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            self._send(400, {"ok": False, "detail": "invalid JSON"})
            return
        if self.path == "/disconnect":
            if not isinstance(payload, dict):
                payload = {}
            code, body = disconnect(payload)
            self._send(code, body)
            return
        if self.path == "/connect":
            if not isinstance(payload, dict):
                self._send(400, {"ok": False, "detail": "invalid payload"})
                return
            code, body = connect_request(payload)
            self._send(code, body)
            return
        self._send(404, {"ok": False, "detail": "not found"})


def main() -> None:
    def _stop(signum, _frame):
        _log(f"signal {signum}, shutting down")
        disconnect({"force": True})
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    _log(f"listening on {LISTEN_HOST}:{LISTEN_PORT}")
    _log("tunnel disconnected")
    try:
        server.serve_forever()
    finally:
        disconnect({"force": True})
        server.server_close()


if __name__ == "__main__":
    main()
