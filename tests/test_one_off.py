from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from fastapi import Request

from app.db import Base
from app.main import add_one_off, confirm_one_off_playlist
from app.models import Video
from app.queue import list_queue, pop_queue_flash


def _inspect(external_id="-220754053_456246718", title="One off talk"):
    return {
        "id": external_id,
        "webpage_url": f"https://vkvideo.ru/video{external_id}",
        "title": title,
        "channel": "Lectures",
        "upload_date": "20240115",
    }


def _playlist_dump():
    return {
        "_type": "playlist",
        "title": "Club talks",
        "channel": "Lectures",
        "entries": [
            {
                "id": "-1_100",
                "title": "First talk",
                "webpage_url": "https://vkvideo.ru/video-1_100",
                "channel": "Lectures",
                "upload_date": "20240101",
            },
            {
                "id": "-1_200",
                "title": "Second talk",
                "webpage_url": "https://vkvideo.ru/video-1_200",
                "channel": "Lectures",
                "upload_date": "20240102",
            },
            {
                "id": "-1_300",
                "title": "Third talk",
                "url": "https://vk.com/video-1_300",
                "uploader": "Lectures",
                "upload_date": "20240103",
            },
        ],
    }


def _request():
    return Request({"type": "http", "method": "POST", "path": "/one-off", "headers": []})


def _video(external_id, *, status="QUEUED", title=None, ignore_reason=None):
    return Video(
        source="vk",
        external_id=external_id,
        webpage_url=f"https://vk.com/video{external_id}",
        title=title or f"Talk {external_id}",
        channel="Channel",
        upload_date="20240115",
        status=status,
        ignore_reason=ignore_reason,
        queue_rank=1,
        next_attempt_at=datetime.now(),
    )


class OneOffQueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.engine = create_engine(f"sqlite:///{self.path}")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)

    def tearDown(self):
        self.engine.dispose()
        os.unlink(self.path)

    async def test_new_url_is_queued_at_front(self):
        with self.Session() as db:
            db.add(_video("-1_old", title="Already waiting"))
            db.commit()

        with self.Session() as db, patch(
            "app.main.inspect_url",
            AsyncMock(return_value=_inspect()),
        ):
            response = await add_one_off(
                _request(),
                "https://vkvideo.ru/video-220754053_456246718",
                db,
            )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/queue")
        with self.Session() as db:
            items = list_queue(db)
            self.assertEqual(
                [item.external_id for item in items],
                ["-220754053_456246718", "-1_old"],
            )
            self.assertEqual(items[0].status, "QUEUED")
            self.assertEqual(pop_queue_flash(db), "Queued: One off talk")

    async def test_ignored_filter_is_requeued(self):
        with self.Session() as db:
            db.add(
                _video(
                    "-220754053_456246718",
                    status="IGNORED_FILTER",
                    title="Too short",
                    ignore_reason="duration",
                )
            )
            db.commit()

        with self.Session() as db, patch(
            "app.main.inspect_url",
            AsyncMock(return_value=_inspect(title="Requested again")),
        ):
            await add_one_off(
                _request(),
                "https://vkvideo.ru/video-220754053_456246718",
                db,
            )

        with self.Session() as db:
            video = db.scalar(select(Video))
            self.assertEqual(video.status, "QUEUED")
            self.assertIsNone(video.ignore_reason)
            self.assertEqual(list_queue(db), [video])
            self.assertEqual(pop_queue_flash(db), "Queued: Too short")

    async def test_ignored_initial_history_is_requeued(self):
        with self.Session() as db:
            db.add(
                _video(
                    "-220754053_456246718",
                    status="IGNORED_INITIAL_HISTORY",
                    title="Old lecture",
                    ignore_reason="initial history",
                )
            )
            db.commit()

        with self.Session() as db, patch(
            "app.main.inspect_url",
            AsyncMock(return_value=_inspect()),
        ):
            await add_one_off(
                _request(),
                "https://vkvideo.ru/video-220754053_456246718",
                db,
            )

        with self.Session() as db:
            video = db.scalar(select(Video))
            self.assertEqual(video.status, "QUEUED")
            self.assertEqual([item.id for item in list_queue(db)], [video.id])

    async def test_completed_is_requeued(self):
        with self.Session() as db:
            db.add(
                _video(
                    "-220754053_456246718",
                    status="COMPLETED",
                    title="Already saved",
                )
            )
            db.commit()

        with self.Session() as db, patch(
            "app.main.inspect_url",
            AsyncMock(return_value=_inspect()),
        ):
            await add_one_off(
                _request(),
                "https://vkvideo.ru/video-220754053_456246718",
                db,
            )

        with self.Session() as db:
            video = db.scalar(select(Video))
            self.assertEqual(video.status, "QUEUED")
            self.assertEqual(list_queue(db), [video])
            self.assertTrue(pop_queue_flash(db).startswith("Queued:"))

    async def test_downloading_is_left_unchanged(self):
        with self.Session() as db:
            db.add(
                _video(
                    "-220754053_456246718",
                    status="DOWNLOADING",
                    title="In flight",
                )
            )
            db.commit()

        with self.Session() as db, patch(
            "app.main.inspect_url",
            AsyncMock(return_value=_inspect()),
        ):
            response = await add_one_off(
                _request(),
                "https://vkvideo.ru/video-220754053_456246718",
                db,
            )

        self.assertEqual(response.headers["location"], "/queue")
        with self.Session() as db:
            video = db.scalar(select(Video))
            self.assertEqual(video.status, "DOWNLOADING")
            self.assertEqual(pop_queue_flash(db), "Already downloading: In flight")

    async def test_playlist_url_opens_picker(self):
        with self.Session() as db, patch(
            "app.main.inspect_playlist_flat",
            AsyncMock(return_value=_playlist_dump()),
        ):
            response = await add_one_off(
                _request(),
                "https://vkvideo.ru/playlist/-1_2",
                db,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.template.name, "one_off_playlist.html")
        self.assertEqual(len(response.context["items"]), 3)
        self.assertEqual(response.context["items"][0]["id"], "-1_100")

    async def test_playlist_confirm_queues_selected_in_order(self):
        import json

        dump = _playlist_dump()
        from app.ytdlp import playlist_pick_items

        items = playlist_pick_items(dump, source_url="https://vkvideo.ru/playlist/-1_2")
        with self.Session() as db:
            db.add(_video("-1_old", title="Already waiting"))
            db.commit()

        with self.Session() as db:
            response = await confirm_one_off_playlist(
                "https://vkvideo.ru/playlist/-1_2",
                json.dumps(items),
                ["-1_300", "-1_100"],
                db,
            )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/queue")
        with self.Session() as db:
            queued = list_queue(db)
            self.assertEqual(
                [item.external_id for item in queued],
                ["-1_300", "-1_100", "-1_old"],
            )
            self.assertEqual(pop_queue_flash(db), "Queued 2 videos from playlist")


class OneOffTitleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from app.ytdlp import clear_pick_title_cache

        clear_pick_title_cache()

    async def test_titles_endpoint_fills_and_caches(self):
        from app.main import api_one_off_titles

        calls: list[str] = []

        async def fake_page(url, external_id=""):
            calls.append(external_id)
            return "Evening lecture"

        item = {
            "id": "-1_9",
            "webpage_url": "https://vkvideo.ru/video-1_9",
            "title": "Video -1_9",
        }
        with patch("app.ytdlp.fetch_page_title", fake_page):
            first = await api_one_off_titles({"items": [item]})
            second = await api_one_off_titles({"items": [item]})

        self.assertEqual(first["pending"], 0)
        self.assertEqual(first["videos"][0]["title"], "Evening lecture")
        self.assertFalse(first["videos"][0]["pending"])
        self.assertEqual(second["videos"][0]["title"], "Evening lecture")
        self.assertEqual(calls, ["-1_9"])

    async def test_titles_endpoint_resolves_four_then_the_rest(self):
        from app.main import api_one_off_titles

        calls: list[str] = []

        async def fake_page(url, external_id=""):
            calls.append(external_id)
            return f"Talk {external_id}"

        items = [
            {
                "id": f"-1_{index}",
                "webpage_url": f"https://vkvideo.ru/video-1_{index}",
                "title": f"Video -1_{index}",
            }
            for index in range(6)
        ]
        with patch("app.ytdlp.fetch_page_title", fake_page):
            first = await api_one_off_titles({"items": items})
            self.assertEqual(len(calls), 4)
            self.assertEqual(first["pending"], 2)
            second = await api_one_off_titles({"items": items})

        self.assertEqual(len(calls), 6)
        self.assertEqual(second["pending"], 0)
        self.assertEqual(
            [row["title"] for row in second["videos"]],
            [f"Talk -1_{index}" for index in range(6)],
        )

    async def test_titles_endpoint_stops_after_a_miss(self):
        from app.main import api_one_off_titles

        calls: list[str] = []

        async def fake_page(url, external_id=""):
            calls.append(external_id)
            return ""

        async def fake_resolve(url, current, external_id=""):
            calls.append(f"resolve:{external_id}")
            return ""

        item = {
            "id": "-1_4",
            "webpage_url": "https://vkvideo.ru/video-1_4",
            "title": "Video -1_4",
        }
        with patch("app.ytdlp.fetch_page_title", fake_page), patch(
            "app.ytdlp.resolve_video_title", fake_resolve
        ):
            first = await api_one_off_titles({"items": [item]})
            second = await api_one_off_titles({"items": [item]})

        self.assertFalse(first["videos"][0]["pending"])
        self.assertEqual(first["videos"][0]["title"], "Video -1_4")
        self.assertEqual(calls, ["-1_4", "resolve:-1_4"])
        self.assertEqual(second["videos"][0]["title"], "Video -1_4")

    def test_picker_page_shows_pending_placeholder(self):
        from app.main import templates
        from app.ytdlp import playlist_pick_items

        items = playlist_pick_items(
            {
                "entries": [
                    {
                        "id": "-1_9",
                        "title": "-1_9",
                        "webpage_url": "https://vkvideo.ru/video-1_9",
                    }
                ]
            }
        )
        with patch("app.buildinfo.gateway_git_sha", return_value=""):
            html = templates.env.get_template("one_off_playlist.html").render(
                source_url="https://vkvideo.ru/playlist/-1_2",
                playlist_title="playlist",
                items=items,
                entries_json="[]",
            )
        self.assertIn("FETCHING NAMES", html)
        self.assertIn('class="loader loader-compact"', html)
        self.assertIn('data-pending="1"', html)
        self.assertIn("Video -1_9", html)
        self.assertIn("/api/one-off/titles", html)

        named = playlist_pick_items(
            {"entries": [{"id": "-1_8", "title": "Named clip"}]}
        )
        with patch("app.buildinfo.gateway_git_sha", return_value=""):
            named_html = templates.env.get_template("one_off_playlist.html").render(
                source_url="https://vkvideo.ru/playlist/-1_2",
                playlist_title="playlist",
                items=named,
                entries_json="[]",
            )
        self.assertNotIn("FETCHING NAMES", named_html)
        self.assertNotIn('data-pending="1"', named_html)


if __name__ == "__main__":
    unittest.main()
