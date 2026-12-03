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

-- Idempotency ledger. One row per exact APK content + Telegram destination.
-- Kept after artifact retention/deletion so a restart or migration can never
-- re-upload the same build to the same chat/topic.
CREATE TABLE IF NOT EXISTS delivery_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    artifact_sha256 TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    message_thread_id TEXT NOT NULL DEFAULT '',
    artifact_id INTEGER,
    job_id INTEGER,
    message_id TEXT,
    status TEXT NOT NULL DEFAULT 'sending',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    destination_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(artifact_sha256, chat_id, message_thread_id)
);
CREATE INDEX IF NOT EXISTS idx_delivery_history_status ON delivery_history(status);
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
            self._backfill_delivery_history(conn)
        finally:
            conn.close()

    @staticmethod
    def _backfill_delivery_history(conn: sqlite3.Connection) -> None:
        """Import legacy sent deliveries without ever inventing a duplicate send."""
        rows = conn.execute(
            "SELECT d.id, d.artifact_id, d.destination_json, d.message_id, d.attempts, "
            "d.created_at, d.updated_at, a.sha256, a.job_id "
            "FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id "
            "WHERE d.status='sent' AND d.message_id IS NOT NULL"
        ).fetchall()
        for row in rows:
            try:
                destination = json.loads(row["destination_json"] or "{}")
            except (TypeError, ValueError):
                destination = {}
            chat_id = str(destination.get("chat_id") or "").strip()
            if not chat_id:
                continue
            thread_id = str(destination.get("message_thread_id") or "").strip()
            conn.execute(
                "INSERT OR IGNORE INTO delivery_history("
                "artifact_sha256,chat_id,message_thread_id,artifact_id,job_id,message_id,"
                "status,attempts,destination_json,created_at,updated_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    row["sha256"], chat_id, thread_id, row["artifact_id"], row["job_id"],
                    str(row["message_id"]), "sent", int(row["attempts"] or 0),
                    row["destination_json"], row["created_at"], row["updated_at"],
                ),
            )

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

    # Delivery idempotency ------------------------------------------------
    def get_delivery_history(
        self, artifact_sha256: str, chat_id: str, message_thread_id: str = ""
    ) -> dict | None:
        return self.query_one(
            "SELECT * FROM delivery_history WHERE artifact_sha256=? AND chat_id=? AND message_thread_id=?",
            (str(artifact_sha256), str(chat_id), str(message_thread_id or "")),
        )

    def claim_delivery(
        self, artifact: dict, destination: dict, chat_id: str, message_thread_id: str = ""
    ) -> tuple[dict, str]:
        """Claim an (APK, destination) pair. Returns (row, state).

        state is "sent" (never upload again), "sending" (already in flight or an
        interrupted attempt, never auto-resend) or "claimed" (safe to upload).
        """
        sha = str(artifact.get("sha256") or "").strip()
        chat_id = str(chat_id or "").strip()
        thread_id = str(message_thread_id or "").strip()
        if not sha or not chat_id:
            raise ValueError("delivery history requires artifact sha256 and chat_id")
        now = iso()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM delivery_history WHERE artifact_sha256=? AND chat_id=? AND message_thread_id=?",
                (sha, chat_id, thread_id),
            ).fetchone()
            if row is not None:
                if row["status"] == "sent":
                    return dict(row), "sent"
                if row["status"] == "sending":
                    return dict(row), "sending"
                conn.execute(
                    "UPDATE delivery_history SET status='sending', attempts=attempts+1, "
                    "error=NULL, updated_at=? WHERE id=?",
                    (now, row["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO delivery_history("
                    "artifact_sha256,chat_id,message_thread_id,artifact_id,job_id,status,"
                    "attempts,destination_json,created_at,updated_at"
                    ") VALUES(?,?,?,?,?, 'sending', 1, ?,?,?)",
                    (
                        sha, chat_id, thread_id, artifact.get("id"), artifact.get("job_id"),
                        self.dumps(destination), now, now,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM delivery_history WHERE artifact_sha256=? AND chat_id=? AND message_thread_id=?",
                (sha, chat_id, thread_id),
            ).fetchone()
            return dict(row), "claimed"

    def finish_delivery(
        self, history_id: int, status: str, message_id: str | None = None, error: str | None = None
    ) -> None:
        self.execute(
            "UPDATE delivery_history SET status=?, message_id=COALESCE(?, message_id), "
            "error=?, updated_at=? WHERE id=?",
            (status, message_id, (error or "")[:1000] if error else None, iso(), history_id),
        )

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
