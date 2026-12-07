from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.models import Subscription, Video
from app.recent import list_recent_downloads, parse_recent_order, parse_recent_range


class RecentFilterParseTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(parse_recent_range(None), "cap")
        self.assertEqual(parse_recent_range("month"), "month")
        self.assertEqual(parse_recent_order(""), "desc")
        self.assertEqual(parse_recent_order("asc"), "asc")


class RecentDownloadQueryTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.engine = create_engine(f"sqlite:///{self.path}")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.now = datetime(2026, 12, 7, 15, 0, 0)

    def tearDown(self):
        self.engine.dispose()
        os.unlink(self.path)

    def _seed(self):
        with self.Session() as db:
            a = Subscription(source_url="https://vk.com/playlist/-1_1", title="Alpha")
            b = Subscription(source_url="https://vk.com/playlist/-2_2", title="Beta")
            db.add_all([a, b])
            db.flush()
            rows = [
                Video(
                    subscription_id=a.id,
                    source="vk",
                    external_id="a1",
                    webpage_url="https://vk.com/video-1_1",
                    title="Today A",
                    channel="Alpha",
                    status="COMPLETED",
                    completed_at=self.now - timedelta(hours=2),
                    created_at=self.now - timedelta(days=3),
                ),
                Video(
                    subscription_id=b.id,
                    source="vk",
                    external_id="b1",
                    webpage_url="https://vk.com/video-2_1",
                    title="Yesterday B",
                    channel="Beta",
                    status="COMPLETED",
                    completed_at=self.now - timedelta(days=1, hours=1),
                    created_at=self.now - timedelta(days=2),
                ),
                Video(
                    subscription_id=a.id,
                    source="vk",
                    external_id="a2",
                    webpage_url="https://vk.com/video-1_2",
                    title="Last Month A",
                    channel="Alpha",
                    status="COMPLETED",
                    completed_at=self.now.replace(month=11, day=10),
                    created_at=self.now.replace(month=11, day=1),
                ),
                Video(
                    subscription_id=a.id,
                    source="vk",
                    external_id="a3",
                    webpage_url="https://vk.com/video-1_3",
                    title="Queued",
                    channel="Alpha",
                    status="QUEUED",
                    created_at=self.now,
                ),
            ]
            db.add_all(rows)
            db.commit()
            return a.id, b.id

    def test_only_completed_and_cap(self):
        a_id, _ = self._seed()
        with self.Session() as db:
            rows = list_recent_downloads(db, current=self.now, range_key="cap")
        self.assertEqual([row.title for row in rows], ["Today A", "Yesterday B", "Last Month A"])
        with self.Session() as db:
            rows = list_recent_downloads(
                db, current=self.now, range_key="today", subscription_id=a_id
            )
        self.assertEqual([row.title for row in rows], ["Today A"])

    def test_month_and_order(self):
        self._seed()
        with self.Session() as db:
            newest = list_recent_downloads(db, current=self.now, range_key="month")
            oldest = list_recent_downloads(
                db, current=self.now, range_key="month", order="asc"
            )
        self.assertEqual([row.title for row in newest], ["Today A", "Yesterday B"])
        self.assertEqual([row.title for row in oldest], ["Yesterday B", "Today A"])
