import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from app.scheduler import CronError, CronExpr, next_run
from app.util import parse_iso

ROME = ZoneInfo("Europe/Rome")


def local_iso(value):
    return parse_iso(value).astimezone(ROME)


class SchedulerTests(unittest.TestCase):
    def test_daily(self):
        after = datetime(2026, 12, 3, 5, 0, tzinfo=ROME)
        value = next_run({"schedule": "daily", "schedule_time": "04:00", "timezone": "Europe/Rome"}, after)
        self.assertEqual(local_iso(value).strftime("%Y-%m-%d %H:%M"), "2026-12-04 04:00")

    def test_weekly_monday(self):
        after = datetime(2026, 12, 3, 5, 0, tzinfo=ROME)
        value = next_run({"schedule": "weekly", "schedule_time": "04:00", "timezone": "Europe/Rome"}, after)
        self.assertEqual(local_iso(value).strftime("%Y-%m-%d %H:%M"), "2026-12-07 04:00")

    def test_monthly(self):
        after = datetime(2026, 12, 3, 5, 0, tzinfo=ROME)
        value = next_run({"schedule": "monthly", "schedule_time": "04:00", "timezone": "Europe/Rome"}, after)
        self.assertEqual(local_iso(value).strftime("%Y-%m-%d %H:%M"), "2027-01-01 04:00")

    def test_manual_has_no_next_run(self):
        self.assertIsNone(next_run({"schedule": "manual"}, datetime(2026, 12, 3, tzinfo=ROME)))
        self.assertIsNone(next_run({"schedule": "disabled"}, datetime(2026, 12, 3, tzinfo=ROME)))

    def test_cron(self):
        expression = CronExpr("*/5 * * * *")
        after = datetime(2026, 12, 3, 12, 1, tzinfo=ROME)
        self.assertEqual(expression.next_after(after).strftime("%H:%M"), "12:05")
        value = next_run(
            {"schedule": "cron", "schedule_cron": "0 4 1 * *", "timezone": "Europe/Rome"},
            after,
        )
        self.assertEqual(local_iso(value).strftime("%Y-%m-%d %H:%M"), "2027-01-01 04:00")

    def test_invalid_cron(self):
        with self.assertRaises(CronError):
            CronExpr("bad")
        with self.assertRaises(CronError):
            CronExpr("0 0 0 0 0")


if __name__ == "__main__":
    unittest.main()
