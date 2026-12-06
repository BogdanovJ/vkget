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

    def test_footer_uses_short_shas_and_built_ago(self):
        with patch("app.buildinfo.IMAGE_GIT_SHA", "7a03596abcdef"), patch(
            "app.buildinfo.IMAGE_YTDLP_VERSION", "2026.12.06"
        ), patch(
            "app.buildinfo.IMAGE_BUILT_AT", "2026-12-06T20:00:00Z"
        ), patch(
            "app.buildinfo.gateway_git_sha", return_value="7a03596"
        ), patch(
            "app.buildinfo.format_ago", side_effect=["6h ago", "2 min ago"]
        ):
            footer = footer_context()
        self.assertEqual(footer["app_sha"], "7a03596")
        self.assertEqual(footer["gateway_sha"], "7a03596")
        self.assertEqual(footer["ytdlp"], "2026.12.06")
        self.assertEqual(footer["built_ago"], "6h ago")
        self.assertEqual(footer["up_ago"], "2 min ago")

    def test_footer_falls_back_when_sha_missing(self):
        with patch("app.buildinfo.IMAGE_GIT_SHA", "unknown"), patch(
            "app.buildinfo.IMAGE_YTDLP_VERSION", ""
        ), patch("app.buildinfo.IMAGE_BUILT_AT", ""), patch(
            "app.buildinfo.gateway_git_sha", return_value=""
        ):
            footer = footer_context()
        self.assertEqual(footer["app_sha"], "dev")
        self.assertEqual(footer["gateway_sha"], "—")
        self.assertEqual(footer["built_ago"], "")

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

    def test_base_footer_shows_version_line(self):
        fake_footer = {
            "app_sha": "7a03596",
            "gateway_sha": "7a03596",
            "ytdlp": "2026.12.06",
            "built_ago": "1h ago",
            "up_ago": "3 min ago",
        }
        with patch.dict(templates.env.globals, {"get_footer": lambda: fake_footer}):
            html = templates.env.get_template("base.html").render()
        self.assertIn("vkget 7a03596", html)
        self.assertIn("vpn-gateway 7a03596", html)
        self.assertIn("yt-dlp 2026.12.06", html)
        self.assertIn("built 1h ago", html)
        self.assertIn("up 3 min ago", html)
        self.assertNotIn("≤720P", html)
        self.assertNotIn("ONE DOWNLOAD AT A TIME", html)


class GatewayStatusShaTests(unittest.TestCase):
    def test_status_payload_includes_git_sha(self):
        from pathlib import Path

        source = (Path(__file__).resolve().parents[1] / "vpn-gateway" / "server.py").read_text()
        self.assertIn("GIT_SHA = (os.getenv(\"VKGET_GIT_SHA\") or \"\").strip()", source)
        self.assertIn('"git_sha": GIT_SHA', source)


if __name__ == "__main__":
    unittest.main()
