from __future__ import annotations

import unittest
from unittest.mock import patch

from app.buildinfo import footer_context, gateway_git_sha
from app.main import templates


class BuildInfoTests(unittest.TestCase):
    def setUp(self):
        # Reset the process-wide gateway SHA cache between cases.
        import app.buildinfo as buildinfo

        with buildinfo._lock:
            buildinfo._gateway_sha = ""
            buildinfo._gateway_checked_at = 0.0

    def test_footer_uses_short_shas(self):
        with patch("app.buildinfo.IMAGE_GIT_SHA", "7a03596abcdef"), patch(
            "app.buildinfo.gateway_git_sha", return_value="7a03596"
        ):
            footer = footer_context()
        self.assertEqual(footer["app_sha"], "7a03596")
        self.assertEqual(footer["gateway_sha"], "7a03596")

    def test_footer_falls_back_when_sha_missing(self):
        with patch("app.buildinfo.IMAGE_GIT_SHA", "unknown"), patch(
            "app.buildinfo.gateway_git_sha", return_value=""
        ):
            footer = footer_context()
        self.assertEqual(footer["app_sha"], "dev")
        self.assertEqual(footer["gateway_sha"], "—")

    def test_gateway_sha_reads_status_payload(self):
        class FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {"git_sha": "aaaaaaaaaaaaaaaa"}

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get(self, url):
                self.url = url
                return FakeResponse()

        with patch(
            "app.buildinfo.gateway_base_url",
            return_value="http://vpn-gateway:8081",
        ), patch("app.buildinfo.httpx.Client", FakeClient):
            self.assertEqual(gateway_git_sha(force=True), "aaaaaaa")

    def test_gateway_sha_falls_back_to_healthz(self):
        class FakeResponse:
            def __init__(self, payload):
                self._payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get(self, url):
                if url.endswith("/status"):
                    return FakeResponse({"connected": False})
                return FakeResponse({"ok": True, "git_sha": "bbbbbbbbbbbb"})

        with patch(
            "app.buildinfo.gateway_base_url",
            return_value="http://vpn-gateway:8081",
        ), patch("app.buildinfo.httpx.Client", FakeClient):
            self.assertEqual(gateway_git_sha(force=True), "bbbbbbb")

    def test_base_footer_shows_version_line(self):
        fake_footer = {"app_sha": "7a03596", "gateway_sha": "7a03596"}
        with patch.dict(templates.env.globals, {"get_footer": lambda: fake_footer}):
            html = templates.env.get_template("base.html").render()
        self.assertIn("vkget 7a03596 · vpn-gateway 7a03596", html)
        self.assertNotIn("yt-dlp", html)
        self.assertNotIn("built ", html)
        self.assertNotIn("≤720P", html)
        self.assertNotIn("ONE DOWNLOAD AT A TIME", html)


class GatewayStatusShaTests(unittest.TestCase):
    def test_status_payload_includes_git_sha(self):
        from pathlib import Path

        source = (Path(__file__).resolve().parents[1] / "vpn-gateway" / "server.py").read_text()
        self.assertIn("GIT_SHA = (os.getenv(\"VKGET_GIT_SHA\") or \"\").strip()", source)
        self.assertIn('"git_sha": GIT_SHA', source)
        self.assertIn('{"ok": True, "git_sha": GIT_SHA}', source)


class VpnPolicyButtonTests(unittest.TestCase):
    def test_enable_and_disable_share_button_size(self):
        vpn_off = {
            "enabled": False,
            "fallback_to_direct": True,
            "status": "OFF",
            "profile": None,
            "profile_name": None,
            "profile_type": None,
            "gateway_available": True,
            "gateway_label": "ONLINE",
            "gateway_detail": "",
            "connected": False,
            "holder": None,
            "holder_label": "",
            "busy": False,
            "exit_ip": None,
            "exit_country": None,
            "last_connected": "NEVER",
            "last_error": None,
        }
        vpn_on = dict(vpn_off)
        vpn_on.update(
            {
                "enabled": True,
                "status": "ON",
                "profile": {"id": 1, "name": "UA"},
                "profile_name": "UA",
                "profile_type": "WireGuard",
            }
        )
        off_html = templates.env.get_template("vpn.html").render(
            vpn=vpn_off, profiles=[], flash=None
        )
        on_html = templates.env.get_template("vpn.html").render(
            vpn=vpn_on, profiles=[], flash=None
        )
        self.assertRegex(off_html, r"<button type=\"submit\">ENABLE VPN</button>")
        self.assertRegex(on_html, r"<button class=\"danger\" type=\"submit\">DISABLE VPN</button>")
        self.assertNotIn("small danger", on_html)


if __name__ == "__main__":
    unittest.main()
