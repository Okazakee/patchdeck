"""Sequential job queue and job logging."""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
import traceback
from pathlib import Path

from .config import Config
from .db import Database
from .pipeline import Pipeline, PipelineError
from .util import iso, redact, remove_tree, utc_now

log = logging.getLogger("patchdeck.jobs")


class BusyError(RuntimeError):
    def __init__(self, message: str, job_id: int | None = None):
        super().__init__(message)
        self.job_id = job_id


class JobLogger:
    def __init__(self, db: Database, job: dict):
        self.db = db
        self.job = job
        self.job_id = job["id"]
        self.path = Path(job["log_path"])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._last_progress = 0.0

    def __call__(self, message: str) -> None:
        message = redact(str(message))
        line = f"[{iso()}] {message}\n"
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
            now = time.time()
            if now - self._last_progress > 1.0:
                self._last_progress = now
                try:
                    self.db.execute(
                        "UPDATE jobs SET progress=? WHERE id=?",
                        (message[:300], self.job_id),
                    )
                except Exception:
                    pass

    def info(self, message: str) -> None:
        self(message)

    def exception(self, message: str) -> None:
        self(message)
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(redact(traceback.format_exc()) + "\n")
                fh.flush()


class JobRunner:
    def __init__(self, cfg: Config, db: Database, pipeline: Pipeline):
        self.cfg = cfg
        self.db = db
        self.pipeline = pipeline
        self.queue: queue.Queue[int | None] = queue.Queue()
        self.stop_event = threading.Event()
        self.worker = threading.Thread(target=self._worker, daemon=True, name="patchdeck-worker")
        self.current_job_id: int | None = None

    def start(self) -> None:
        self.recover()
        self.worker.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.queue.put(None)
        self.worker.join(timeout=10)

    def recover(self) -> None:
        rows = self.db.query("SELECT id FROM jobs WHERE status IN ('running','queued')")
        for row in rows:
            self.db.execute(
                "UPDATE jobs SET status='failed', finished_at=?, error=?, progress=NULL WHERE id=?",
                (iso(), "Interrupted by service restart; retry the job", row["id"]),
            )
        if rows:
            log.warning("Marked %s interrupted job(s) as failed", len(rows))
        # Abandoned temporary build directories older than 24 hours.
        cutoff = time.time() - 24 * 3600
        try:
            for child in self.cfg.tmp_dir.iterdir():
                if child.is_dir() and child.stat().st_mtime < cutoff:
                    remove_tree(child)
        except OSError:
            pass

    def _active_job_for_profile(self, profile_id: int) -> dict | None:
        return self.db.query_one(
            "SELECT * FROM jobs WHERE profile_id=? AND status IN ('queued','running') "
            "AND kind IN ('build','check') ORDER BY id DESC LIMIT 1",
            (profile_id,),
        )

    def enqueue(
        self,
        *,
        kind: str,
        profile_id: int | None = None,
        source_id: int | None = None,
        trigger: str = "manual",
        force: bool = False,
        upload_id: str | None = None,
        artifact_id: int | None = None,
    ) -> int:
        if kind in {"build", "check"} and profile_id:
            active = self._active_job_for_profile(profile_id)
            if active:
                raise BusyError(f"A job is already {active['status']} for this profile", active["id"])
        if kind == "source_refresh" and source_id:
            active = self.db.query_one(
                "SELECT * FROM jobs WHERE source_id=? AND kind='source_refresh' AND status IN ('queued','running') LIMIT 1",
                (source_id,),
            )
            if active:
                raise BusyError("A refresh is already running for this source", active["id"])
        payload = {"force": bool(force), "upload_id": upload_id, "artifact_id": artifact_id}
        now = iso()
        job_id = self.db.execute(
            "INSERT INTO jobs(profile_id,source_id,kind,status,trigger,payload_json,created_at,progress) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (profile_id, source_id, kind, "queued", trigger, self.db.dumps(payload), now, "Queued"),
        )
        log_path = self.cfg.logs_dir / f"job-{job_id}.log"
        self.db.execute("UPDATE jobs SET log_path=? WHERE id=?", (str(log_path), job_id))
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"[{now}] Job #{job_id} queued ({kind}, trigger={trigger})\n")
        self.queue.put(job_id)
        return job_id

    def _worker(self) -> None:
        while not self.stop_event.is_set():
            job_id = self.queue.get()
            if job_id is None:
                break
            try:
                self._run_job(job_id)
            except Exception:
                log.exception("Unhandled job failure for #%s", job_id)
            finally:
                self.queue.task_done()

    def _run_job(self, job_id: int) -> None:
        job = self.db.query_one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if not job or job["status"] != "queued":
            return
        payload = self.db.loads(job.get("payload_json"), {}) or {}
        logger = JobLogger(self.db, job)
        self.current_job_id = job_id
        started = iso()
        self.db.execute("UPDATE jobs SET status='running', started_at=?, progress='Starting' WHERE id=?", (started, job_id))
        logger(f"Job #{job_id} started")
        try:
            result: dict
            if job["kind"] == "source_refresh":
                if not job.get("source_id"):
                    raise PipelineError("Source refresh job has no source")
                variant = self.pipeline.sources.refresh(job["source_id"], force=True)
                result = {
                    "source_id": job["source_id"],
                    "bundle_version": variant.get("bundle_version"),
                    "bundle_name": variant.get("bundle_name"),
                    "patcher_version": variant.get("patcher_version"),
                    "package_count": len((variant.get("metadata") or {}).get("packages") or {}),
                    "patch_count": (variant.get("metadata") or {}).get("patch_count", 0),
                }
                logger(f"Source refreshed: {result['bundle_name']} v{result['bundle_version']}")
            elif job["kind"] == "check":
                profile = self._profile(job)
                result = self.pipeline.check(profile, logger)
            elif job["kind"] == "build":
                profile = self._profile(job)
                result = self.pipeline.build(
                    profile,
                    job,
                    logger,
                    force=bool(payload.get("force")),
                    upload_id=payload.get("upload_id"),
                )
            elif job["kind"] == "delivery":
                artifact_id = payload.get("artifact_id")
                if not artifact_id:
                    raise PipelineError("Delivery job has no artifact")
                result = self.pipeline.retry_deliveries(int(artifact_id), logger)
            else:
                raise PipelineError(f"Unknown job kind {job['kind']}")

            if result.get("skipped"):
                status = "skipped"
                reason = result.get("reason") or "No changes"
            else:
                status = "success"
                reason = None
            artifact_id = result.get("artifact_id") or payload.get("artifact_id")
            self.db.execute(
                "UPDATE jobs SET status=?, finished_at=?, progress=?, error=NULL, reason=?, result_json=?, "
                "artifact_id=?, app_version=?, bundle_version=? WHERE id=?",
                (
                    status,
                    iso(),
                    "Skipped" if status == "skipped" else "Completed",
                    reason,
                    self.db.dumps(result),
                    artifact_id,
                    result.get("app_version"),
                    result.get("bundle_version"),
                    job_id,
                ),
            )
            logger("Job finished: " + status + (f" ({reason})" if reason else ""))
        except BusyError as exc:
            logger.exception(str(exc))
            self.db.execute(
                "UPDATE jobs SET status='failed', finished_at=?, error=?, progress='Failed' WHERE id=?",
                (iso(), redact(str(exc)), job_id),
            )
        except Exception as exc:
            message = redact(str(exc) or exc.__class__.__name__)
            logger.exception("Job failed: " + message)
            self.db.execute(
                "UPDATE jobs SET status='failed', finished_at=?, error=?, progress='Failed' WHERE id=?",
                (iso(), message[:2000], job_id),
            )
        finally:
            self.current_job_id = None

    def _profile(self, job: dict) -> dict:
        if not job.get("profile_id"):
            raise PipelineError("Job has no profile")
        profile = self.db.query_one("SELECT * FROM profiles WHERE id=?", (job["profile_id"],))
        if not profile:
            raise PipelineError("Profile no longer exists")
        return profile

    def stats(self) -> dict:
        counts = {row["status"]: row["count"] for row in self.db.query(
            "SELECT status, COUNT(*) AS count FROM jobs GROUP BY status"
        )}
        running = self.db.query_one(
            "SELECT * FROM jobs WHERE status='running' ORDER BY id DESC LIMIT 1"
        )
        queued = self.db.query_one(
            "SELECT COUNT(*) AS count FROM jobs WHERE status='queued'"
        )
        return {
            "counts": counts,
            "running": running,
            "queued": queued["count"] if queued else 0,
        }
