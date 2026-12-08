from __future__ import annotations

import os
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.applog import (
    LEVEL_DEBUG,
    LEVEL_ERROR,
    LEVEL_INFO,
    LEVEL_WARN,
    MAX_EVENTS,
    clear_events,
    download_line,
    emit,
    list_events,
    min_level_for_filter,
    parse_filter_mode,
)
from app.db import Base, get_db
from app.main import app
from app.models import LogEvent


class ApplogHelperTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.engine = create_engine(f"sqlite:///{self.path}")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)

        from app import applog

        self._old_session = applog.SessionLocal
        applog.SessionLocal = self.Session

    def tearDown(self):
        from app import applog

        applog.SessionLocal = self._old_session
        self.engine.dispose()
        os.unlink(self.path)

    def test_filter_modes(self):
        self.assertEqual(parse_filter_mode("warnings"), "warnings")
        self.assertEqual(min_level_for_filter("debug"), LEVEL_DEBUG)
        self.assertEqual(min_level_for_filter("info"), LEVEL_INFO)
        self.assertEqual(min_level_for_filter("warnings"), LEVEL_WARN)
        self.assertEqual(min_level_for_filter("nope"), LEVEL_INFO)

    def test_emit_list_and_filter(self):
        emit(LEVEL_DEBUG, "FlareSolverr cookies fetched.", source="ytdlp")
        emit(LEVEL_INFO, "Queued: Talk", source="queue")
        emit(LEVEL_WARN, "Falling back to direct download.", source="vpn")
        emit(LEVEL_ERROR, "Failed: Talk — timed out.", source="download")

        with self.Session() as db:
            debug_rows = list_events(db, min_level=LEVEL_DEBUG)
            info_rows = list_events(db, min_level=LEVEL_INFO)
            warn_rows = list_events(db, min_level=LEVEL_WARN)

        self.assertEqual(len(debug_rows), 4)
        self.assertEqual([row.message for row in info_rows], [
            "Failed: Talk — timed out.",
            "Falling back to direct download.",
            "Queued: Talk",
        ])
        self.assertEqual([row.level for row in warn_rows], [LEVEL_ERROR, LEVEL_WARN])
        self.assertNotIn("Queued: Talk", [row.message for row in warn_rows])

    def test_prune_keeps_newest(self):
        for index in range(MAX_EVENTS + 25):
            emit(LEVEL_INFO, f"Event {index}")
        with self.Session() as db:
            rows = db.scalars(select(LogEvent).order_by(LogEvent.id.asc())).all()
        self.assertEqual(len(rows), MAX_EVENTS)
        self.assertEqual(rows[0].message, "Event 25")
        self.assertEqual(rows[-1].message, f"Event {MAX_EVENTS + 24}")

    def test_clear(self):
        emit(LEVEL_INFO, "Queued: One")
        with self.Session() as db:
            removed = clear_events(db)
            left = list_events(db, min_level=LEVEL_DEBUG)
        self.assertEqual(removed, 1)
        self.assertEqual(left, [])

    def test_download_line(self):
        self.assertEqual(
            download_line(ok=True, title="Lecture", channel="Club"),
            "Downloaded: Lecture · Club",
        )
        self.assertEqual(
            download_line(ok=False, title="Lecture", detail="Timed out."),
            "Failed: Lecture — Timed out.",
        )


class LogsRouteTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.engine = create_engine(f"sqlite:///{self.path}")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)

        from app import applog

        self._old_session = applog.SessionLocal
        applog.SessionLocal = self.Session

        def override_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_db
        self.client = TestClient(app)

    def tearDown(self):
        from app import applog

        applog.SessionLocal = self._old_session
        app.dependency_overrides.clear()
        self.engine.dispose()
        os.unlink(self.path)

    def test_api_and_page_respect_level(self):
        emit(LEVEL_INFO, "Queued: Talk", source="queue")
        emit(LEVEL_DEBUG, "VPN disabled — using direct download.", source="vpn")

        info = self.client.get("/api/logs?level=info")
        self.assertEqual(info.status_code, 200)
        messages = [row["message"] for row in info.json()["events"]]
        self.assertIn("Queued: Talk", messages)
        self.assertNotIn("VPN disabled — using direct download.", messages)

        warnings = self.client.get("/api/logs?level=warnings")
        self.assertEqual(warnings.json()["events"], [])

        page = self.client.get("/logs?level=info")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Queued: Talk", page.text)
        self.assertIn("AUTO REFRESH", page.text)

    def test_clear_route(self):
        emit(LEVEL_INFO, "Queued: Talk")
        response = self.client.post("/logs/clear", data={"level": "info"}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/logs?level=info")
        with self.Session() as db:
            self.assertEqual(list_events(db, min_level=LEVEL_DEBUG), [])


if __name__ == "__main__":
    unittest.main()
