from __future__ import annotations

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.models import VpnProfile
from app.vpn.ovpn import OvpnError, sanitize_ovpn
from app.vpn.profiles import ProfileError, create_profile, delete_profile, update_profile
from app.vpn.runtime import download_with_vpn
from app.vpn.settings import is_vpn_enabled, selected_profile, set_vpn_enabled
from app.vpn.wireguard import WireGuardError, sanitize_wireguard


VALID_OVPN = """client
dev tun
proto udp
remote 5.143.1.10 1194
nobind
persist-key
<ca>
-----BEGIN CERTIFICATE-----
MIIB
-----END CERTIFICATE-----
</ca>
"""

DANGEROUS_OVPN = """client
dev tun
proto udp
remote 5.143.1.10 1194
script-security 2
up /bin/true
down /bin/true
plugin evil.so
config /tmp/other.ovpn
<ca>
-----BEGIN CERTIFICATE-----
MIIB
-----END CERTIFICATE-----
</ca>
"""

WG_PRIV = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
WG_PUB = "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB="
VALID_WG = f"""[Interface]
PrivateKey = {WG_PRIV}
Address = 10.0.0.2/32
[Peer]
PublicKey = {WG_PUB}
Endpoint = 185.10.20.30:51820
AllowedIPs = 0.0.0.0/0
"""


class VpnCase(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.engine = create_engine(f"sqlite:///{self.path}")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)

    def tearDown(self):
        self.engine.dispose()
        os.unlink(self.path)

    def add_profile(self, **kwargs) -> VpnProfile:
        values = {
            "name": "Russian VPS",
            "vpn_type": "openvpn",
            "config_text": VALID_OVPN,
            "enabled": True,
            "is_default": False,
            "fallback_to_direct": True,
        }
        values.update(kwargs)
        with self.Session() as db:
            if values.get("is_default"):
                return create_profile(
                    db,
                    name=values["name"],
                    vpn_type=values["vpn_type"],
                    config_text=values["config_text"],
                    enabled=values["enabled"],
                    is_default=True,
                    fallback_to_direct=values["fallback_to_direct"],
                )
            row = VpnProfile(**values)
            db.add(row)
            db.commit()
            db.refresh(row)
            return row


class SettingsTests(VpnCase):
    def test_env_default_is_off(self):
        with self.Session() as db:
            self.assertFalse(is_vpn_enabled(db))

    def test_runtime_switch_overrides_env(self):
        with self.Session() as db:
            set_vpn_enabled(db, True)
            self.assertTrue(is_vpn_enabled(db))
            set_vpn_enabled(db, False)
            self.assertFalse(is_vpn_enabled(db))


class ProfileTests(VpnCase):
    def test_create_openvpn_and_wireguard(self):
        with self.Session() as db:
            ovpn = create_profile(db, name="OVPN", vpn_type="openvpn", config_text=VALID_OVPN)
            wg = create_profile(db, name="WG", vpn_type="wireguard", config_text=VALID_WG)
            self.assertEqual(ovpn.vpn_type, "openvpn")
            self.assertEqual(wg.vpn_type, "wireguard")
            self.assertTrue(ovpn.is_default)
            self.assertFalse(wg.is_default)

    def test_edit_and_delete(self):
        with self.Session() as db:
            row = create_profile(db, name="One", vpn_type="openvpn", config_text=VALID_OVPN)
            update_profile(db, row, name="Two", fallback_to_direct=False)
            db.refresh(row)
            self.assertEqual(row.name, "Two")
            self.assertFalse(row.fallback_to_direct)
            delete_profile(db, row)
            self.assertIsNone(db.get(VpnProfile, row.id))

    def test_only_one_selected_profile(self):
        with self.Session() as db:
            first = create_profile(db, name="A", vpn_type="openvpn", config_text=VALID_OVPN)
            second = create_profile(
                db,
                name="B",
                vpn_type="wireguard",
                config_text=VALID_WG,
                is_default=True,
            )
            self.assertTrue(db.get(VpnProfile, second.id).is_default)
            self.assertFalse(db.get(VpnProfile, first.id).is_default)
            self.assertEqual(selected_profile(db).id, second.id)

    def test_disabled_profile_is_not_selected(self):
        with self.Session() as db:
            row = create_profile(db, name="Off", vpn_type="openvpn", config_text=VALID_OVPN)
            update_profile(db, row, enabled=False)
            self.assertIsNone(selected_profile(db))

    def test_disabling_another_profile_keeps_the_selected_one(self):
        with self.Session() as db:
            selected = create_profile(
                db, name="Selected", vpn_type="openvpn", config_text=VALID_OVPN, is_default=True
            )
            other = create_profile(db, name="Other", vpn_type="wireguard", config_text=VALID_WG)
            update_profile(db, other, enabled=False)
            self.assertEqual(selected_profile(db).id, selected.id)
            self.assertTrue(db.get(VpnProfile, selected.id).is_default)

    def test_type_change_rejects_a_config_for_the_old_type(self):
        with self.Session() as db:
            row = create_profile(db, name="WG", vpn_type="wireguard", config_text=VALID_WG)
            stored = row.config_text
            with self.assertRaises(ProfileError):
                update_profile(db, row, vpn_type="openvpn")
            db.rollback()
            fresh = db.get(VpnProfile, row.id)
            self.assertEqual(fresh.vpn_type, "wireguard")
            self.assertEqual(fresh.config_text, stored)


class ValidationTests(unittest.TestCase):
    def test_valid_openvpn_accepted(self):
        cleaned = sanitize_ovpn(VALID_OVPN)
        self.assertIn("remote 5.143.1.10 1194", cleaned.text)

    def test_dangerous_openvpn_rejected(self):
        with self.assertRaises(OvpnError) as ctx:
            sanitize_ovpn(DANGEROUS_OVPN)
        message = str(ctx.exception)
        self.assertIn("script-security", message)
        self.assertIn("plugin", message)

    def test_malformed_openvpn_rejected(self):
        with self.assertRaises(OvpnError):
            sanitize_ovpn("this is not a vpn config")

    def test_valid_wireguard_accepted(self):
        cleaned = sanitize_wireguard(VALID_WG)
        self.assertIn("[Peer]", cleaned.text)
        self.assertIn("185.10.20.30:51820", cleaned.endpoint)

    def test_wireguard_dns_accepted_but_stripped(self):
        with_dns = VALID_WG.replace(
            "Address = 10.0.0.2/32\n",
            "Address = 10.0.0.2/32\nDNS = 10.64.0.1\n",
        )
        cleaned = sanitize_wireguard(with_dns)
        self.assertIn("Address = 10.0.0.2/32", cleaned.text)
        self.assertNotIn("DNS", cleaned.text)
        self.assertIn("[Peer]", cleaned.text)

    def test_wireguard_forces_table_off(self):
        with_table = VALID_WG.replace(
            "Address = 10.0.0.2/32\n",
            "Address = 10.0.0.2/32\nTable = auto\nFwMark = 0xca6c\n",
        )
        cleaned = sanitize_wireguard(with_table)
        self.assertIn("Table = off", cleaned.text)
        self.assertNotIn("Table = auto", cleaned.text)
        self.assertNotIn("FwMark", cleaned.text)
        self.assertEqual(cleaned.text.count("Table ="), 1)

    def test_malformed_wireguard_rejected(self):
        with self.assertRaises(WireGuardError) as ctx:
            sanitize_wireguard("[Interface]\nPrivateKey = nope\n")
        self.assertIn("[Peer]", str(ctx.exception))
        self.assertNotIn("ValueError", str(ctx.exception))


class DownloadFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_never_contacts_gateway_or_proxy(self):
        calls: list[str] = []

        async def download(url, channel, proxy=None):
            calls.append(proxy or "direct")
            return 0, "/tmp/ok.mp4", "ok"

        with patch("app.vpn.runtime.is_vpn_enabled", return_value=False), patch(
            "app.vpn.runtime.manager.connect", new=AsyncMock()
        ) as connect:
            rc, path, log = await download_with_vpn(download, "https://vk.com/video-1_2", "ch")
        self.assertEqual(rc, 0)
        self.assertEqual(path, "/tmp/ok.mp4")
        self.assertEqual(calls, ["direct"])
        connect.assert_not_called()

    async def test_enabled_uses_proxy_when_connect_works(self):
        calls: list[str] = []
        profile = SimpleNamespace(
            id=1,
            name="Russian VPS",
            vpn_type="wireguard",
            enabled=True,
            fallback_to_direct=True,
        )

        async def download(url, channel, proxy=None):
            calls.append(proxy or "direct")
            return 0, "/tmp/vpn.mp4", "vpn ok"

        with patch("app.vpn.runtime.is_vpn_enabled", return_value=True), patch(
            "app.vpn.runtime.selected_profile", return_value=profile
        ), patch("app.vpn.runtime.fallback_to_direct", return_value=True), patch(
            "app.vpn.runtime.SessionLocal", _session_with(profile)
        ), patch(
            "app.vpn.runtime.manager.connect",
            new=AsyncMock(return_value=SimpleNamespace(ok=True, detail="connected")),
        ), patch(
            "app.vpn.runtime.manager.disconnect", new=AsyncMock()
        ), patch(
            "app.vpn.runtime.proxy_url", return_value="socks5://vpn-gateway:1080"
        ), patch("app.vpn.runtime.mark_profile_success"):
            rc, path, log = await download_with_vpn(download, "https://vk.com/video-1_2", "ch")
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["socks5://vpn-gateway:1080"])

    async def test_connect_failure_falls_back(self):
        calls: list[str] = []
        profile = SimpleNamespace(
            id=1,
            name="Russian VPS",
            vpn_type="openvpn",
            enabled=True,
            fallback_to_direct=True,
        )

        async def download(url, channel, proxy=None):
            calls.append(proxy or "direct")
            return 0, "/tmp/direct.mp4", "direct"

        with patch("app.vpn.runtime.is_vpn_enabled", return_value=True), patch(
            "app.vpn.runtime.selected_profile", return_value=profile
        ), patch("app.vpn.runtime.fallback_to_direct", return_value=True), patch(
            "app.vpn.runtime.SessionLocal", _session_with(profile)
        ), patch(
            "app.vpn.runtime.manager.connect",
            new=AsyncMock(return_value=SimpleNamespace(ok=False, detail="handshake timeout")),
        ), patch("app.vpn.runtime.mark_profile_failure"):
            rc, path, log = await download_with_vpn(download, "https://vk.com/video-1_2", "ch")
        self.assertEqual(path, "/tmp/direct.mp4")
        self.assertEqual(calls, ["direct"])

    async def test_vpn_download_failure_disconnects_then_direct(self):
        calls: list[str] = []
        profile = SimpleNamespace(
            id=1,
            name="Russian VPS",
            vpn_type="openvpn",
            enabled=True,
            fallback_to_direct=True,
        )

        async def download(url, channel, proxy=None):
            calls.append(proxy or "direct")
            if proxy:
                return 1, None, "proxy connection lost"
            return 0, "/tmp/direct.mp4", "direct"

        disconnect = AsyncMock()
        with patch("app.vpn.runtime.is_vpn_enabled", return_value=True), patch(
            "app.vpn.runtime.selected_profile", return_value=profile
        ), patch("app.vpn.runtime.fallback_to_direct", return_value=True), patch(
            "app.vpn.runtime.SessionLocal", _session_with(profile)
        ), patch(
            "app.vpn.runtime.manager.connect",
            new=AsyncMock(return_value=SimpleNamespace(ok=True, detail="connected")),
        ), patch("app.vpn.runtime.manager.disconnect", new=disconnect), patch(
            "app.vpn.runtime.proxy_url", return_value="socks5://vpn-gateway:1080"
        ), patch("app.vpn.runtime.mark_profile_failure"):
            rc, path, log = await download_with_vpn(download, "https://vk.com/video-1_2", "ch")
        self.assertEqual(path, "/tmp/direct.mp4")
        self.assertEqual(calls, ["socks5://vpn-gateway:1080", "direct"])
        disconnect.assert_awaited()

    async def test_failure_without_fallback_stays_failed(self):
        profile = SimpleNamespace(
            id=1,
            name="Russian VPS",
            vpn_type="openvpn",
            enabled=True,
            fallback_to_direct=False,
        )

        async def download(url, channel, proxy=None):
            raise AssertionError("direct path must not run")

        with patch("app.vpn.runtime.is_vpn_enabled", return_value=True), patch(
            "app.vpn.runtime.selected_profile", return_value=profile
        ), patch("app.vpn.runtime.fallback_to_direct", return_value=False), patch(
            "app.vpn.runtime.SessionLocal", _session_with(profile)
        ), patch(
            "app.vpn.runtime.manager.connect",
            new=AsyncMock(return_value=SimpleNamespace(ok=False, detail="down")),
        ), patch("app.vpn.runtime.mark_profile_failure"):
            rc, path, log = await download_with_vpn(download, "https://vk.com/video-1_2", "ch")
        self.assertEqual(rc, 1)
        self.assertIsNone(path)
        self.assertIn("down", log)

    async def test_internal_typeerror_does_not_retry_direct(self):
        calls: list[str] = []
        profile = SimpleNamespace(
            id=1,
            name="Russian VPS",
            vpn_type="openvpn",
            enabled=True,
            config_text="config",
            fallback_to_direct=True,
        )

        async def download(url, channel, proxy=None):
            calls.append(proxy or "direct")
            raise TypeError("bad format string")

        with patch("app.vpn.runtime.is_vpn_enabled", return_value=True), patch(
            "app.vpn.runtime.selected_profile", return_value=profile
        ), patch("app.vpn.runtime.fallback_to_direct", return_value=True), patch(
            "app.vpn.runtime.SessionLocal", _session_with(profile)
        ), patch(
            "app.vpn.runtime.manager.connect",
            new=AsyncMock(return_value=SimpleNamespace(ok=True, detail="connected")),
        ), patch("app.vpn.runtime.manager.disconnect", new=AsyncMock()), patch(
            "app.vpn.runtime.proxy_url", return_value="socks5://vpn-gateway:1080"
        ):
            with self.assertRaises(TypeError):
                await download_with_vpn(download, "https://vk.com/video-1_2", "ch")
        self.assertEqual(calls, ["socks5://vpn-gateway:1080"])

    async def test_no_profile_falls_back(self):
        calls: list[str] = []

        async def download(url, channel, proxy=None):
            calls.append(proxy or "direct")
            return 0, "/tmp/direct.mp4", "ok"

        with patch("app.vpn.runtime.is_vpn_enabled", return_value=True), patch(
            "app.vpn.runtime.selected_profile", return_value=None
        ), patch("app.vpn.runtime.fallback_to_direct", return_value=True), patch(
            "app.vpn.runtime.SessionLocal", _session_with(None)
        ):
            rc, path, log = await download_with_vpn(download, "https://vk.com/video-1_2", "ch")
        self.assertEqual(calls, ["direct"])
        self.assertEqual(path, "/tmp/direct.mp4")


def _session_with(profile):
    class _CM:
        def __enter__(self):
            return SimpleNamespace(get=lambda _cls, _id: profile)

        def __exit__(self, *args):
            return False

    return lambda: _CM()


class YtdlpProxyTests(unittest.TestCase):
    def test_common_args_adds_proxy_only_when_asked(self):
        from app.ytdlp import common_args

        args, cleanup = common_args()
        self.assertNotIn("--proxy", args)
        if cleanup:
            os.unlink(cleanup)
        args, cleanup = common_args(proxy="socks5://vpn-gateway:1080")
        self.assertIn("--proxy", args)
        self.assertIn("socks5://vpn-gateway:1080", args)
        if cleanup:
            os.unlink(cleanup)


class GatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        gateway_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "vpn-gateway")
        )
        if gateway_dir not in sys.path:
            sys.path.insert(0, gateway_dir)

    def test_wireguard_dns_accepted_but_stripped(self):
        from wg import sanitize_wireguard as sanitize_gateway_wg

        with_dns = VALID_WG.replace(
            "Address = 10.0.0.2/32\n",
            "Address = 10.0.0.2/32\nDNS = 10.64.0.1\n",
        )
        cleaned = sanitize_gateway_wg(with_dns)
        self.assertIn("Address = 10.0.0.2/32", cleaned)
        self.assertNotIn("DNS", cleaned)
        self.assertIn("Table = off", cleaned)
        self.assertIn("[Peer]", cleaned)

    def test_wireguard_forces_table_off(self):
        from wg import sanitize_wireguard as sanitize_gateway_wg

        with_table = VALID_WG.replace(
            "Address = 10.0.0.2/32\n",
            "Address = 10.0.0.2/32\nTable = auto\nFwMark = 0xca6c\n",
        )
        cleaned = sanitize_gateway_wg(with_table)
        self.assertIn("Table = off", cleaned)
        self.assertNotIn("Table = auto", cleaned)
        self.assertNotIn("FwMark", cleaned)
        self.assertEqual(cleaned.count("Table ="), 1)

    def test_wg_apply_routes_full_tunnel(self):
        from server import _wg_apply_routes

        calls: list[list[str]] = []

        def fake_run(args, **kwargs):
            calls.append(list(args))
            stdout = ""
            if args[:4] == ["ip", "-4", "route", "get"]:
                stdout = (
                    f"{args[4]} via 10.42.0.1 dev eth0 src 10.42.0.10 uid 0\n"
                    "    cache"
                )
            elif args[:4] == ["ip", "-4", "route", "show"] and args[-1:] == ["default"]:
                stdout = "default via 10.42.0.1 dev eth0"
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

        config = (
            VALID_WG.replace("AllowedIPs = 0.0.0.0/0", "AllowedIPs = 0.0.0.0/0, ::/0")
        )
        with patch("server.subprocess.run", side_effect=fake_run):
            route, saved = _wg_apply_routes(config)
        self.assertEqual(route, "185.10.20.30/32")
        self.assertEqual(saved, ("10.42.0.1", "eth0"))
        joined = [" ".join(c) for c in calls]
        self.assertTrue(any("route get 185.10.20.30" in j for j in joined))
        self.assertTrue(any("route replace 185.10.20.30/32 via 10.42.0.1 dev eth0" in j for j in joined))
        self.assertTrue(any("route replace default dev wg0" in j for j in joined))
        self.assertTrue(any("10.42.0.0/16" in j for j in joined))
        self.assertTrue(any("10.43.0.0/16" in j for j in joined))

    def test_wg_apply_routes_recovers_without_default(self):
        from server import _wg_apply_routes

        def fake_run(args, **kwargs):
            stdout = ""
            if args[:4] == ["ip", "-4", "route", "get"]:
                return SimpleNamespace(returncode=2, stdout="", stderr="Network is unreachable")
            if args[:4] == ["ip", "-4", "route", "show"] and args[-1:] == ["default"]:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if args[:4] == ["ip", "-4", "route", "show"]:
                stdout = "10.42.0.0/24 dev eth0 proto kernel scope link src 10.42.0.15"
            if args[:5] == ["ip", "-4", "-o", "addr", "show"]:
                stdout = "2: eth0    inet 10.42.0.15/24 scope global eth0"
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

        with patch("server.subprocess.run", side_effect=fake_run):
            route, saved = _wg_apply_routes(VALID_WG)
        self.assertEqual(route, "185.10.20.30/32")
        self.assertEqual(saved, ("10.42.0.1", "eth0"))

    def test_wg_restore_default_on_cleanup(self):
        from server import _cleanup_locked, _state

        calls: list[list[str]] = []

        def fake_run(args, **kwargs):
            calls.append(list(args))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        _state.update({
            "connected": True,
            "type": "wireguard",
            "workdir": None,
            "proc": None,
            "wg_endpoint_route": "185.10.20.30/32",
            "wg_saved_default": ("10.42.0.1", "eth0"),
            "holder": "test",
        })
        with patch("server.subprocess.run", side_effect=fake_run):
            _cleanup_locked()
        joined = [" ".join(c) for c in calls]
        self.assertTrue(
            any("route replace default via 10.42.0.1 dev eth0" in j for j in joined)
        )
        self.assertIsNone(_state["wg_saved_default"])
        self.assertFalse(_state["connected"])

    def test_disconnect_blocks_non_download_holder(self):
        from server import _state, disconnect

        _state.update({
            "connected": True,
            "holder": "download",
            "type": "wireguard",
            "detail": "connected",
            "workdir": None,
            "proc": None,
            "iface": "wg0",
            "wg_endpoint_route": None,
            "endpoint_ip": None,
        })
        code, body = disconnect({"holder": "test"})
        self.assertEqual(code, 409)
        self.assertTrue(_state["connected"])
        self.assertEqual(_state["holder"], "download")
        self.assertIn("download", body["detail"])
        code, body = disconnect({"force": True})
        self.assertEqual(code, 200)
        self.assertFalse(_state["connected"])
        self.assertIsNone(_state["holder"])

    def test_broken_pipe_is_swallowed(self):
        from server import write_http_body

        def boom(_body):
            raise BrokenPipeError(32, "Broken pipe")

        self.assertFalse(write_http_body(boom, b"{}"))

        def reset(_body):
            raise ConnectionResetError(104, "Connection reset")

        self.assertFalse(write_http_body(reset, b"{}"))
        written = []
        self.assertTrue(write_http_body(written.append, b"ok"))

    def test_failed_connect_releases_the_lock_and_clears_state(self):
        from server import _lock, _state, connect_request

        class _Proc:
            def poll(self):
                return None

            def terminate(self):
                return None

            def wait(self, timeout=None):
                return 0

            def kill(self):
                return None

        def boom(_payload):
            _state["connected"] = True
            _state["proc"] = _Proc()
            _state["workdir"] = "/tmp/vkget-should-not-remain"
            _state["type"] = "openvpn"
            raise RuntimeError("connect exploded")

        with patch("server.connect", side_effect=boom):
            code, body = connect_request({"type": "openvpn", "config": "x"})
        self.assertEqual(code, 500)
        self.assertFalse(body["ok"])
        self.assertFalse(_state["connected"])
        self.assertIsNone(_state["proc"])
        self.assertIsNone(_state["workdir"])
        self.assertIsNone(_state.get("wg_endpoint_route"))
        self.assertTrue(_lock.acquire(blocking=False))
        _lock.release()

    def test_connect_rejects_unknown_type(self):
        from server import connect

        code, body = connect({"type": "l2tp", "config": "x"})
        self.assertEqual(code, 400)
        self.assertFalse(body["ok"])

    def test_openvpn_and_wireguard_cleanup_on_failure(self):
        from server import _connect_openvpn, _connect_wireguard

        code, body = _connect_openvpn({"config": "not-a-config"})
        self.assertEqual(code, 400)

        with patch("server.subprocess.run") as run:
            run.side_effect = OSError("no wg-quick")
            code, body = _connect_wireguard({"config": VALID_WG})
        self.assertEqual(code, 502)
        self.assertIn("WireGuard failed", body["detail"])


class GatewayStatusCopyTests(unittest.TestCase):
    def test_dns_failure_is_not_running(self):
        from app.vpn.status import explain_gateway_failure

        label, detail = explain_gateway_failure("[Errno -2] Name or service not known")
        self.assertEqual(label, "NOT RUNNING")
        self.assertNotIn("Errno", detail)
        self.assertIn("not deployed", detail)

    def test_connection_refused_is_not_running(self):
        from app.vpn.status import explain_gateway_failure

        label, detail = explain_gateway_failure("Connection refused")
        self.assertEqual(label, "NOT RUNNING")

    def test_empty_url_is_not_configured(self):
        from app.vpn.status import explain_gateway_failure, gateway_status_sync

        label, detail = explain_gateway_failure("unconfigured")
        self.assertEqual(label, "NOT CONFIGURED")
        with patch("app.vpn.status.gateway_base_url", return_value=""):
            status = gateway_status_sync()
        self.assertEqual(status["label"], "NOT CONFIGURED")
        self.assertFalse(status["available"])

    def test_probe_hides_raw_exception(self):
        from app.vpn.status import gateway_status_sync

        with patch("app.vpn.status.gateway_base_url", return_value="http://vkget-vpn-gateway:8081"), patch(
            "app.vpn.status.httpx.Client"
        ) as client_cls:
            client_cls.return_value.__enter__.return_value.get.side_effect = OSError(
                -2, "Name or service not known"
            )
            status = gateway_status_sync()
        self.assertEqual(status["label"], "NOT RUNNING")
        self.assertNotIn("Errno", status["detail"])
        self.assertNotIn("Name or service not known", status["detail"])

    def test_busy_only_when_download_holds_tunnel(self):
        from app.vpn.status import vpn_busy_detail

        self.assertIsNone(
            vpn_busy_detail({"connected": False, "holder": None})
        )
        self.assertIsNone(
            vpn_busy_detail({"connected": True, "holder": "test"})
        )
        self.assertIn(
            "download",
            vpn_busy_detail({"connected": True, "holder": "download"}) or "",
        )

    def test_dashboard_hides_stale_exit_when_disconnected(self):
        from app.vpn.status import vpn_dashboard_status

        profile = SimpleNamespace(
            name="Amsterdam",
            display_type=lambda: "WireGuard",
            last_connected_at=None,
            last_exit_ip="193.32.249.166",
            last_exit_country="NL",
            last_error="old resolvconf failure",
            id=1,
            vpn_type="wireguard",
            enabled=True,
            is_default=True,
            fallback_to_direct=True,
            last_failed_at=None,
            last_latency_ms=None,
            successful_connections=1,
            failed_connections=1,
            config_text="",
        )
        with patch("app.vpn.status.is_vpn_enabled", return_value=True), patch(
            "app.vpn.status.selected_profile", return_value=profile
        ), patch(
            "app.vpn.status.fallback_to_direct", return_value=True
        ), patch(
            "app.vpn.status.gateway_status_sync",
            return_value={
                "connected": False,
                "holder": None,
                "available": True,
                "label": "ONLINE",
                "detail": "",
                "endpoint_ip": None,
            },
        ), patch(
            "app.vpn.status.serialize_profile", return_value={"id": 1, "name": "Amsterdam"}
        ):
            status = vpn_dashboard_status(SimpleNamespace())
        self.assertFalse(status["connected"])
        self.assertIsNone(status["exit_ip"])
        self.assertFalse(status["busy"])


if __name__ == "__main__":
    unittest.main()
