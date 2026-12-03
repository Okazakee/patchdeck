"""Lightweight scheduler: daily/weekly/monthly/cron, no external service."""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .db import Database
from .util import iso, parse_iso, utc_now


class CronError(ValueError):
    pass


def _parse_field(value: str, low: int, high: int) -> set[int]:
    result: set[int] = set()
    for part in value.split(","):
        part = part.strip()
        if not part:
            raise CronError(f"Empty cron field: {value}")
        step = 1
        if "/" in part:
            base, step_text = part.split("/", 1)
            try:
                step = int(step_text)
            except ValueError as exc:
                raise CronError(f"Invalid cron step: {part}") from exc
            if step <= 0:
                raise CronError(f"Invalid cron step: {part}")
            part = base
        if part == "*":
            start, end = low, high
        elif "-" in part:
            start_text, end_text = part.split("-", 1)
            try:
                start, end = int(start_text), int(end_text)
            except ValueError as exc:
                raise CronError(f"Invalid cron range: {part}") from exc
        else:
            try:
                start = end = int(part)
            except ValueError as exc:
                raise CronError(f"Invalid cron value: {part}") from exc
        if start < low or end > high or start > end:
            raise CronError(f"Cron value out of range: {part}")
        result.update(range(start, end + 1, step))
    return result


class CronExpr:
    def __init__(self, expression: str):
        fields = expression.split()
        if len(fields) != 5:
            raise CronError("Cron expression must have exactly 5 fields")
        self.minutes = _parse_field(fields[0], 0, 59)
        self.hours = _parse_field(fields[1], 0, 23)
        self.days = _parse_field(fields[2], 1, 31)
        self.months = _parse_field(fields[3], 1, 12)
        dow = _parse_field(fields[4], 0, 7)
        self.dows = {0 if value == 7 else value for value in dow}
        self.dom_restricted = fields[2] != "*"
        self.dow_restricted = fields[4] != "*"
        self.expression = expression

    def matches(self, dt: datetime) -> bool:
        if dt.minute not in self.minutes or dt.hour not in self.hours or dt.month not in self.months:
            return False
        dom_ok = dt.day in self.days
        dow_ok = dt.weekday() in self.dows
        if self.dom_restricted and self.dow_restricted:
            return dom_ok or dow_ok
        return dom_ok and dow_ok

    def next_after(self, dt: datetime) -> datetime | None:
        candidate = dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = candidate + timedelta(days=366)
        while candidate <= limit:
            if self.matches(candidate):
                return candidate
            candidate += timedelta(minutes=1)
        return None


def _parse_time(value: str | None) -> tuple[int, int]:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", (value or "04:00").strip())
    if not match:
        return 4, 0
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return 4, 0
    return hour, minute


def timezone_for(profile: dict, fallback: str = "Europe/Rome") -> ZoneInfo:
    name = profile.get("timezone") or fallback
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return ZoneInfo(fallback)


def next_run(profile: dict, after: datetime | None = None, default_timezone: str = "Europe/Rome") -> str | None:
    schedule = (profile.get("schedule") or "monthly").strip().lower()
    if schedule in {"manual", "disabled", "off"}:
        return None
    after = after or utc_now()
    tz = timezone_for(profile, default_timezone)
    local = after.astimezone(tz)
    hour, minute = _parse_time(profile.get("schedule_time"))
    candidate: datetime | None = None
    if schedule == "daily":
        candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= local:
            candidate += timedelta(days=1)
    elif schedule == "weekly":
        days_ahead = (0 - local.weekday()) % 7  # Monday
        candidate = (local + timedelta(days=days_ahead)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        if candidate <= local:
            candidate += timedelta(days=7)
    elif schedule == "monthly":
        candidate = local.replace(day=1, hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= local:
            if local.month == 12:
                candidate = candidate.replace(year=local.year + 1, month=1, day=1)
            else:
                candidate = candidate.replace(month=local.month + 1, day=1)
    elif schedule == "cron":
        expression = CronExpr(profile.get("schedule_cron") or "")
        candidate = expression.next_after(local)
    else:
        return None
    if candidate is None:
        return None
    return iso(candidate.astimezone(timezone.utc))


class Scheduler(threading.Thread):
    def __init__(self, db: Database, runner, *, interval: int = 20):
        super().__init__(daemon=True, name="patchdeck-scheduler")
        self.db = db
        self.runner = runner
        self.interval = interval
        self.stop_event = threading.Event()

    def seed(self) -> None:
        default_tz = self.db.get_setting("timezone", "Europe/Rome")
        for profile in self.db.query("SELECT * FROM profiles WHERE enabled=1"):
            if profile.get("next_run_at"):
                continue
            value = next_run(profile, default_timezone=default_tz)
            if value:
                self.db.execute("UPDATE profiles SET next_run_at=? WHERE id=?", (value, profile["id"]))

    def stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        self.seed()
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception:
                import logging

                logging.getLogger("patchdeck.scheduler").exception("scheduler tick failed")
            self.stop_event.wait(self.interval)

    def tick(self) -> None:
        now = utc_now()
        default_tz = self.db.get_setting("timezone", "Europe/Rome")
        rows = self.db.query(
            "SELECT * FROM profiles WHERE enabled=1 AND next_run_at IS NOT NULL AND next_run_at<=?",
            (iso(now),),
        )
        for profile in rows:
            active = self.db.query_one(
                "SELECT id FROM jobs WHERE profile_id=? AND status IN ('queued','running') LIMIT 1",
                (profile["id"],),
            )
            if active:
                continue
            try:
                self.runner.enqueue(
                    kind="build",
                    profile_id=profile["id"],
                    trigger="schedule",
                    force=False,
                )
            except Exception:
                # Keep the due time; retry on the next tick.
                continue
            value = next_run(profile, after=now + timedelta(seconds=1), default_timezone=default_tz)
            self.db.execute("UPDATE profiles SET next_run_at=? WHERE id=?", (value, profile["id"]))
