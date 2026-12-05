from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy.exc import OperationalError

from app.config import DEFAULT_DATABASE_URL, build_database_url
from app.db import ensure_sqlite_parent, engine_kwargs, wait_for_database
from app.scheduler import (
    DB_BACKOFF_MAX_SECONDS,
    SCHEDULER_SLEEP_SECONDS,
    scheduler_loop,
)


class DatabaseUrlTests(unittest.TestCase):
    def test_default_is_sqlite_under_data(self):
        import os

        with patch.dict(os.environ):
            os.environ.pop("DATABASE_URL", None)
            self.assertEqual(build_database_url(), DEFAULT_DATABASE_URL)
            self.assertTrue(DEFAULT_DATABASE_URL.startswith("sqlite:////data/"))

    def test_explicit_database_url_wins(self):
        import os

        with patch.dict(
            os.environ,
            {"DATABASE_URL": "sqlite:////tmp/custom-vkget.db"},
        ):
            self.assertEqual(
                build_database_url(), "sqlite:////tmp/custom-vkget.db"
            )


class EngineKwargsTests(unittest.TestCase):
    def test_sqlite_gets_check_same_thread_false(self):
        kwargs = engine_kwargs("sqlite:////tmp/vkget.db")
        self.assertTrue(kwargs["pool_pre_ping"])
        self.assertEqual(kwargs["connect_args"]["check_same_thread"], False)

    def test_non_sqlite_skips_connect_args(self):
        kwargs = engine_kwargs("postgresql+psycopg://vkget@db/vkget")
        self.assertNotIn("connect_args", kwargs)


class EnsureSqliteParentTests(unittest.TestCase):
    def test_creates_missing_parent_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "nested" / "vkget.db"
            ensure_sqlite_parent(f"sqlite:///{db_path}")
            self.assertTrue(db_path.parent.is_dir())

    def test_memory_url_is_noop(self):
        ensure_sqlite_parent("sqlite:///:memory:")


class WaitForDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_retries_until_init_succeeds(self):
        calls = {"n": 0}

        def init():
            calls["n"] += 1
            if calls["n"] < 3:
                raise OSError("database file locked")

        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        with patch("app.db.reset_pool") as reset:
            await wait_for_database(init, sleep=fake_sleep, initial=2, maximum=30)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(sleeps, [2, 4])
        self.assertEqual(reset.call_count, 2)


class SchedulerDatabaseBackoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_connection_refused_disposes_pool_and_backs_off(self):
        error = OperationalError(
            "(sqlite3.OperationalError) unable to open database file",
            None,
            None,
        )
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)
            if len(sleeps) >= 2:
                raise asyncio.CancelledError()

        with patch("app.scheduler.SessionLocal", side_effect=error), patch(
            "app.scheduler.reset_pool"
        ) as reset, patch("app.scheduler.asyncio.sleep", side_effect=fake_sleep):
            with self.assertRaises(asyncio.CancelledError):
                await scheduler_loop()

        self.assertEqual(sleeps[0], SCHEDULER_SLEEP_SECONDS)
        self.assertEqual(sleeps[1], SCHEDULER_SLEEP_SECONDS * 2)
        self.assertGreaterEqual(reset.call_count, 2)
        self.assertLessEqual(sleeps[1], DB_BACKOFF_MAX_SECONDS)
