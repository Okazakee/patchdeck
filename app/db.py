"""SQLite persistence. No ORM, no migrations framework: one schema, one file."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .util import iso

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT 'stable',
    pinned_version TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    trusted INTEGER NOT NULL DEFAULT 0,
    variants_json TEXT NOT NULL DEFAULT '{}',
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    package TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    source_ids TEXT NOT NULL DEFAULT '[]',
    channel TEXT NOT NULL DEFAULT 'stable',
    pinned_version TEXT,
    arch TEXT NOT NULL DEFAULT 'arm64-v8a',
    provider_order TEXT NOT NULL DEFAULT '',
    manual_apk_url TEXT NOT NULL DEFAULT '',
    patch_mode TEXT NOT NULL DEFAULT 'default',
    patch_selection TEXT NOT NULL DEFAULT '{}',
    schedule TEXT NOT NULL DEFAULT 'monthly',
    schedule_time TEXT NOT NULL DEFAULT '04:00',
    schedule_cron TEXT NOT NULL DEFAULT '',
    timezone TEXT NOT NULL DEFAULT 'Europe/Rome',
    telegram_json TEXT NOT NULL DEFAULT '[]',
    retention_count INTEGER NOT NULL DEFAULT 3,
    retention_days INTEGER NOT NULL DEFAULT 180,
    allow_experimental INTEGER NOT NULL DEFAULT 0,
    next_run_at TEXT,
    last_fingerprint TEXT,
    last_build_at TEXT,
    last_app_version TEXT,
    last_bundle_version TEXT,
    last_artifact_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id INTEGER,
    source_id INTEGER,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    trigger TEXT NOT NULL DEFAULT 'manual',
    fingerprint TEXT,
    app_version TEXT,
    bundle_version TEXT,
    arch TEXT,
    reason TEXT,
    error TEXT,
    result_json TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    log_path TEXT,
    artifact_id INTEGER,
    progress TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    FOREIGN KEY(profile_id) REFERENCES profiles(id) ON DELETE SET NULL,
    FOREIGN KEY(source_id) REFERENCES sources(id) ON DELETE SET NULL,
    FOREIGN KEY(artifact_id) REFERENCES artifacts(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_profile_created ON jobs(profile_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);

CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id INTEGER NOT NULL,
    job_id INTEGER,
    filename TEXT NOT NULL,
    path TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    package TEXT,
    app_version TEXT,
    bundle_version TEXT,
    arch TEXT,
    cert_sha256 TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(profile_id) REFERENCES profiles(id) ON DELETE CASCADE,
    FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_artifacts_profile_created ON artifacts(profile_id, created_at DESC);

CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    artifact_id INTEGER NOT NULL,
    destination_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    message_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(artifact_id) REFERENCES artifacts(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_deliveries_artifact ON deliveries(artifact_id);
"""

DEFAULTS = {
    "timezone": "Europe/Rome",
    "default_schedule": "monthly",
    "default_schedule_time": "04:00",
    "telegram_enabled": "0",
    "telegram_token": "",
    "telegram_chat_id": "",
    "telegram_api_base": "https://api.telegram.org",
    "telegram_topic_id": "",
    "providers": "archive_org,apkpure",
    "source_refresh_hours": "12",
    "max_download_mb": "500",
    "build_timeout_seconds": "3600",
    "retention_count": "3",
    "retention_days": "180",
    "allow_private_urls": "0",
    "java_opts": "",
    "keystore_created_at": "",
    "keystore_sha256": "",
    "cli_version": "",
}


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
            now = iso()
            for key, value in DEFAULTS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value, updated_at) VALUES(?,?,?)",
                    (key, value, now),
                )
        finally:
            conn.close()

    def execute(self, sql: str, params: tuple | list = ()) -> int:
        conn = self.connect()
        try:
            cur = conn.execute(sql, params)
            return cur.lastrowid or 0
        finally:
            conn.close()

    def query(self, sql: str, params: tuple | list = ()) -> list[dict]:
        conn = self.connect()
        try:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def query_one(self, sql: str, params: tuple | list = ()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    # Settings -------------------------------------------------------------
    def get_setting(self, key: str, default: str = "") -> str:
        row = self.query_one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, str(value), iso()),
        )

    def settings(self) -> dict[str, str]:
        return {row["key"]: row["value"] for row in self.query("SELECT key,value FROM settings")}

    def get_int(self, key: str, default: int) -> int:
        try:
            return int(self.get_setting(key, str(default)))
        except ValueError:
            return default

    def get_bool(self, key: str, default: bool = False) -> bool:
        return self.get_setting(key, "1" if default else "0").lower() in {"1", "true", "yes", "on"}

    # JSON helpers ---------------------------------------------------------
    @staticmethod
    def loads(value: str | None, default):
        if not value:
            return default
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def dumps(value: Any) -> str:
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
