from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.catalogue import (
    DEFAULT_PER_PAGE,
    catalogue_page,
    get_catalogue_per_page,
    parse_per_page,
    set_catalogue_per_page,
)
from app.db import Base
from app.main import templates
from app.models import Subscription, Video


class CataloguePagingTests(unittest.TestCase):
    def test_parse_and_page_math(self):
        self.assertEqual(parse_per_page("50"), 50)
        self.assertIsNone(parse_per_page("17"))
        self.assertIsNone(parse_per_page(""))
        paging = catalogue_page(120, 2, 50)
        self.assertEqual(paging["page"], 2)
        self.assertEqual(paging["pages"], 3)
        self.assertEqual(paging["offset"], 50)
        self.assertTrue(paging["has_prev"])
        self.assertTrue(paging["has_next"])
        empty = catalogue_page(0, 9, 50)
        self.assertEqual(empty["page"], 1)
        self.assertEqual(empty["pages"], 1)

    def test_persists_per_page_preference(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        engine = create_engine(f"sqlite:///{path}")
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine, expire_on_commit=False)
        try:
            with Session() as db:
                self.assertEqual(get_catalogue_per_page(db), DEFAULT_PER_PAGE)
                set_catalogue_per_page(db, 100)
                self.assertEqual(get_catalogue_per_page(db), 100)
                set_catalogue_per_page(db, 17)
                self.assertEqual(get_catalogue_per_page(db), DEFAULT_PER_PAGE)
        finally:
            engine.dispose()
            os.unlink(path)


class CatalogueTemplateTests(unittest.TestCase):
    def test_subscription_catalogue_shows_per_page_and_pager(self):
        class FakeSub:
            id = 4
            source_url = "https://vk.com/playlist/-1_2"
            enabled = True
            next_scan_at = None
            last_scan_at = None
            last_scan_result = None
            last_error = None
            initial_last_n = 3
            min_duration_seconds = 0
            extra_stop_words = ""
            watch_future = True
            retention_days = None

            def display_title(self):
                return "Algebra"

            def newest_video_line(self):
                return ""

        paging = catalogue_page(120, 2, 50)
        html = templates.env.get_template("subscription.html").render(
            sub=FakeSub(),
            videos=[],
            already=False,
            titles_pending=False,
            paging=paging,
            retention_label="KEEP",
        )
        self.assertIn("PER PAGE", html)
        self.assertIn('name="per_page"', html)
        self.assertIn(">50</option>", html)
        self.assertIn("PAGE 2 / 3", html)
        self.assertIn("page=1&per_page=50", html)
        self.assertIn("page=3&per_page=50", html)


class VisiblePageResolveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.engine = create_engine(f"sqlite:///{self.path}")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)

    def tearDown(self):
        self.engine.dispose()
        os.unlink(self.path)

    async def test_resolve_for_ids_prefers_visible_rows(self):
        with self.Session() as db:
            sub = Subscription(
                source_url="https://vk.com/playlist/-1_2",
                title="Algebra",
                enabled=True,
            )
            db.add(sub)
            db.flush()
            visible = Video(
                subscription_id=sub.id,
                source="vk",
                external_id="-1_visible",
                webpage_url="https://vk.com/video-1_visible",
                title="NA",
                channel="Unknown",
                status="IGNORED_INITIAL_HISTORY",
            )
            other = Video(
                subscription_id=sub.id,
                source="vk",
                external_id="-1_other",
                webpage_url="https://vk.com/video-1_other",
                title="NA",
                channel="Unknown",
                status="IGNORED_INITIAL_HISTORY",
            )
            db.add_all([visible, other])
            db.commit()
            visible_id = visible.id
            other_id = other.id

        seen: list[str] = []

        async def fake_resolve(url, *, title="", channel="", upload_date=None, external_id=""):
            seen.append(url)
            return {
                "title": "Visible talk",
                "channel": "Algebra",
                "upload_date": "20240115",
            }

        with patch("app.scheduler.SessionLocal", self.Session), patch(
            "app.scheduler.resolve_video_metadata",
            side_effect=fake_resolve,
        ):
            from app.scheduler import resolve_placeholder_titles_for_ids

            await resolve_placeholder_titles_for_ids([visible_id], limit=1)

        self.assertEqual(seen, ["https://vk.com/video-1_visible"])
        with self.Session() as db:
            rows = {
                row.id: row
                for row in db.scalars(select(Video)).all()
            }
            self.assertEqual(rows[visible_id].title, "Visible talk")
            self.assertEqual(rows[other_id].title, "NA")
