from __future__ import annotations

import unittest
from datetime import datetime
from unittest.mock import patch

from app.scan_days import next_scan_at, parse_scan_days, serialize_scan_days


class ScanDaysParseTests(unittest.TestCase):
    def test_blank_means_every_day(self):
        self.assertEqual(parse_scan_days(""), {0, 1, 2, 3, 4, 5, 6})
        self.assertEqual(serialize_scan_days(set()), "0,1,2,3,4,5,6")

    def test_selected_days(self):
        self.assertEqual(parse_scan_days("0,2,4"), {0, 2, 4})
        self.assertEqual(serialize_scan_days({4, 0}), "0,4")


class NextScanScheduleTests(unittest.TestCase):
    def test_all_days_keeps_jittered_instant(self):
        start = datetime(2026, 12, 7, 10, 0, 0)  # Monday
        with patch("app.scan_days.random.randint", return_value=180):
            landed = next_scan_at(
                start,
                scan_days="0,1,2,3,4,5,6",
                min_hours=3,
                max_hours=3,
            )
        self.assertEqual(landed, datetime(2026, 12, 7, 13, 0, 0))

    def test_snaps_forward_to_allowed_weekday(self):
        start = datetime(2026, 12, 7, 10, 0, 0)  # Monday
        with patch("app.scan_days.random.randint", return_value=60):
            landed = next_scan_at(
                start,
                scan_days="2,4",  # Wed, Fri
                min_hours=1,
                max_hours=1,
            )
        # +1h lands Monday 11:00 → advance to Wednesday same clock
        self.assertEqual(landed.weekday(), 2)
        self.assertEqual(landed.hour, 11)
        self.assertEqual(landed.day, 9)
