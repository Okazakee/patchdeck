"""HTTP server and JSON API. Stdlib only: ThreadingHTTPServer + a small router."""
from __future__ import annotations

import hmac
import json
import logging
import mimetypes
import os
import re
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import APP_NAME, VERSION, Config
from .db import Database
from .jobs import BusyError
from .metadata import (
    allowed_versions,
    custom_selection,
    default_selection,
    eligible_patches,
    selection_keys,
    sort_versions,
    validate_options,
    version_conflicts,
    version_key,
)
from .patcher import MorpheCli
from .pipeline import Pipeline, PipelineError
from .providers import ProviderManager, parse_arch_prefs
from .scheduler import CronError, CronExpr, next_run
from .signing import KeystoreInfo
from .sources import SourceError, SourceManager
from .telegram import DeliveryError, TelegramClient
from .util import (
    atomic_json,
    human_size,
    iso,
    parse_iso,
    redact,
    safe_filename,
    safe_package,
    sha256_file,
    utc_now,
)

log = logging.getLogger("patchdeck.api")

STATIC_DIR = Path(__file__).parent / "web"
PUBLIC_PATHS = {"/", "/index.html", "/app.js", "/style.css", "/favicon.svg", "/api/health"}


class ApiError(Exception):
    def __init__(self, status: int, message: str, code: str = "error"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


@dataclass
class FileResponse:
    path: Path
    filename: str
    content_type: str = "application/vnd.android.package-archive"


@dataclass
class Request:
    method: str
    path: str
    query: dict
    headers: Any
    body: bytes
    rfile: Any
    content_length: int
    client_ip: str

    def json(self) -> dict:
        if not self.body:
            return {}
        try:
            value = json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, f"Invalid JSON body: {exc}", "invalid_json") from exc
        if not isinstance(value, dict):
            raise ApiError(400, "JSON body must be an object", "invalid_json")
        return value

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name, default) or default

    def q(self, name: str, default: str = "") -> str:
        values = self.query.get(name) or []
        return values[0] if values else default

    def q_int(self, name: str, default: int, low: int = 0, high: int = 1000) -> int:
        try:
            return max(low, min(high, int(self.q(name, str(default)))))
        except ValueError:
            return default


@dataclass
class AppContext:
    cfg: Config
    db: Database
    cli: MorpheCli
    sources: SourceManager
    providers: ProviderManager
    telegram: TelegramClient
    pipeline: Pipeline
    runner: Any
    scheduler: Any
    started_at: float = field(default_factory=time.time)


class Api:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx
        self.routes: list[tuple[str, re.Pattern, Callable, bool]] = []
        self._register()

    def _route(self, method: str, pattern: str, auth: bool = True):
        def decorator(func):
            self.routes.append((method, re.compile(f"^{pattern}$"), func, auth))
            return func

        return decorator

    def _register(self):
        r = self._route

        @r("GET", r"/api/health", auth=False)
        def health(req):
            return {
                "status": "ok",
                "app": APP_NAME,
                "version": VERSION,
                "cli_version": self.ctx.pipeline.cli_version,
                "keystore_ready": bool(self.ctx.pipeline.keystore),
                "time": iso(),
            }

        @r("GET", r"/api/me")
        def me(req):
            return {"authenticated": True, "app": APP_NAME, "version": VERSION}

        @r("GET", r"/api/dashboard")
        def dashboard(req):
            return self.dashboard()

        @r("GET", r"/api/profiles")
        def profiles_list(req):
            rows = self.ctx.db.query("SELECT * FROM profiles ORDER BY name COLLATE NOCASE")
            return {"profiles": [self.profile_detail(row, summary=True) for row in rows]}

        @r("POST", r"/api/profiles")
        def profiles_create(req):
            profile_id = self.create_profile(req.json())
            return 201, {"profile": self.profile_detail(self.get_profile(profile_id))}

        @r("GET", r"/api/profiles/(?P<pid>\d+)")
        def profiles_get(req, pid):
            return {"profile": self.profile_detail(self.get_profile(int(pid)))}

        @r("PATCH", r"/api/profiles/(?P<pid>\d+)")
        def profiles_update(req, pid):
            self.update_profile(int(pid), req.json())
            return {"profile": self.profile_detail(self.get_profile(int(pid)))}

        @r("DELETE", r"/api/profiles/(?P<pid>\d+)")
        def profiles_delete(req, pid):
            self.get_profile(int(pid))
            self.ctx.db.execute("DELETE FROM profiles WHERE id=?", (int(pid),))
            return {"deleted": True, "id": int(pid)}

        @r("GET", r"/api/profiles/(?P<pid>\d+)/patches")
        def profiles_patches(req, pid):
            profile = self.get_profile(int(pid))
            return self.patches_catalog(profile)

        @r("POST", r"/api/profiles/(?P<pid>\d+)/check")
        def profiles_check(req, pid):
            profile = self.get_profile(int(pid))
            job_id = self.ctx.runner.enqueue(kind="check", profile_id=profile["id"], trigger="manual")
            return 202, {"job_id": job_id}

        @r("POST", r"/api/profiles/(?P<pid>\d+)/build")
        def profiles_build(req, pid):
            profile = self.get_profile(int(pid))
            body = req.json()
            upload_id = (body.get("upload_id") or "").strip() or None
            job_id = self.ctx.runner.enqueue(
                kind="build",
                profile_id=profile["id"],
                trigger="manual",
                force=bool(body.get("force")),
                upload_id=upload_id,
            )
            return 202, {"job_id": job_id}

        @r("GET", r"/api/profiles/(?P<pid>\d+)/artifacts")
        def profiles_artifacts(req, pid):
            profile = self.get_profile(int(pid))
            rows = self.ctx.db.query(
                "SELECT * FROM artifacts WHERE profile_id=? ORDER BY created_at DESC, id DESC LIMIT ?",
                (profile["id"], req.q_int("limit", 50, 1, 200)),
            )
            return {"artifacts": [self.artifact_view(row) for row in rows]}

        @r("GET", r"/api/dashboard/check-all")
        def dashboard_check_all_get(req):
            # GET kept only to make accidental browser navigation harmless.
            raise ApiError(405, "Use POST /api/actions/check-all", "method_not_allowed")

        @r("POST", r"/api/actions/check-all")
        def actions_check_all(req):
            return self.bulk_action("check", bool(req.json().get("force")))

        @r("POST", r"/api/actions/build-all")
        def actions_build_all(req):
            return self.bulk_action("build", bool(req.json().get("force")))

        @r("GET", r"/api/sources")
        def sources_list(req):
            return {"sources": self.ctx.sources.list_sources()}

        @r("POST", r"/api/sources")
        def sources_create(req):
            body = req.json()
            try:
                source = self.ctx.sources.create(
                    name=(body.get("name") or "").strip(),
                    kind=(body.get("kind") or "github").strip(),
                    url=(body.get("url") or "").strip(),
                    channel=(body.get("channel") or "stable").strip(),
                    pinned_version=(body.get("pinned_version") or "").strip() or None,
                    trusted=bool(body.get("trusted")),
                    enabled=body.get("enabled", True) is not False,
                    refresh=False,
                )
            except SourceError as exc:
                raise ApiError(400, str(exc), "source_error") from exc
            job_id = self.ctx.runner.enqueue(
                kind="source_refresh", source_id=source["id"], trigger="manual"
            )
            return 201, {"source": source, "job_id": job_id}

        @r("POST", r"/api/sources/upload")
        def sources_upload(req):
            return self.upload_local_source(req)

        @r("PATCH", r"/api/sources/(?P<sid>\d+)")
        def sources_update(req, sid):
            body = req.json()
            return {"source": self.ctx.sources.update(int(sid), body)}

        @r("DELETE", r"/api/sources/(?P<sid>\d+)")
        def sources_delete(req, sid):
            self.ctx.sources.delete(int(sid))
            return {"deleted": True, "id": int(sid)}

        @r("POST", r"/api/sources/(?P<sid>\d+)/refresh")
        def sources_refresh(req, sid):
            self.ctx.sources.get_row(int(sid))
            body = req.json()
            # Source refresh can take a minute on a cold GitHub/CDN connection;
            # run it in the sequential job queue so proxies and browsers do not
            # time out on a synchronous request.
            job_id = self.ctx.runner.enqueue(
                kind="source_refresh", source_id=int(sid), trigger="manual"
            )
            return 202, {
                "job_id": job_id,
                "source": self.ctx.sources.view(self.ctx.sources.get_row(int(sid))),
            }

        @r("GET", r"/api/sources/(?P<sid>\d+)/patches")
        def sources_patches(req, sid):
            row = self.ctx.sources.get_row(int(sid))
            catalog = self.ctx.sources.catalog(int(sid), row["channel"], row.get("pinned_version"))
            if not catalog:
                raise ApiError(409, "Source has no cached metadata; refresh it first", "source_not_ready")
            package = req.q("package")
            patches = catalog.get("patches") or []
            if package:
                patches = [p for p in patches if not p.get("packages") or package in p["packages"]]
            return {
                "source": self.ctx.sources.view(row),
                "bundle": {
                    "version": catalog.get("bundle_version"),
                    "name": catalog.get("bundle_name"),
                    "patcher_version": catalog.get("patcher_version"),
                    "sha256": catalog.get("bundle_sha256"),
                    "generated_at": catalog.get("generated_at"),
                },
                "packages": catalog.get("packages") or {},
                "patches": patches,
            }

        @r("GET", r"/api/jobs")
        def jobs_list(req):
            clauses = []
            params: list[Any] = []
            status = req.q("status")
            if status:
                clauses.append("status=?")
                params.append(status)
            profile_id = req.q("profile_id")
            if profile_id.isdigit():
                clauses.append("profile_id=?")
                params.append(int(profile_id))
            kind = req.q("kind")
            if kind:
                clauses.append("kind=?")
                params.append(kind)
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            limit = req.q_int("limit", 50, 1, 200)
            params.append(limit)
            rows = self.ctx.db.query(
                f"SELECT * FROM jobs{where} ORDER BY id DESC LIMIT ?", tuple(params)
            )
            return {"jobs": [self.job_view(row, include_result=False) for row in rows]}

        @r("GET", r"/api/jobs/(?P<jid>\d+)")
        def jobs_get(req, jid):
            job = self.ctx.db.query_one("SELECT * FROM jobs WHERE id=?", (int(jid),))
            if not job:
                raise ApiError(404, "Job not found", "not_found")
            return {"job": self.job_view(job, include_result=True)}

        @r("GET", r"/api/jobs/(?P<jid>\d+)/log")
        def jobs_log(req, jid):
            job = self.ctx.db.query_one("SELECT * FROM jobs WHERE id=?", (int(jid),))
            if not job:
                raise ApiError(404, "Job not found", "not_found")
            path = Path(job.get("log_path") or "")
            if not path.exists():
                return 200, {"log": "", "note": "Log file not found"}
            text = path.read_text(encoding="utf-8", errors="replace")
            if not req.q("full"):
                lines = text.splitlines()
                text = "\n".join(lines[-500:])
            return 200, {"log": text, "truncated": not bool(req.q("full"))}

        @r("POST", r"/api/jobs/(?P<jid>\d+)/retry-delivery")
        def jobs_retry(req, jid):
            job = self.ctx.db.query_one("SELECT * FROM jobs WHERE id=?", (int(jid),))
            if not job:
                raise ApiError(404, "Job not found", "not_found")
            if not job.get("artifact_id"):
                raise ApiError(409, "This job has no artifact", "no_artifact")
            new_job = self.ctx.runner.enqueue(
                kind="delivery", profile_id=job.get("profile_id"), artifact_id=job["artifact_id"], trigger="manual"
            )
            return 202, {"job_id": new_job}

        @r("GET", r"/api/artifacts")
        def artifacts_list(req):
            clauses = []
            params: list[Any] = []
            profile_id = req.q("profile_id")
            if profile_id.isdigit():
                clauses.append("profile_id=?")
                params.append(int(profile_id))
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            limit = req.q_int("limit", 50, 1, 200)
            params.append(limit)
            rows = self.ctx.db.query(
                f"SELECT * FROM artifacts{where} ORDER BY created_at DESC, id DESC LIMIT ?", tuple(params)
            )
            return {"artifacts": [self.artifact_view(row) for row in rows]}

        @r("GET", r"/api/artifacts/(?P<aid>\d+)/deliveries")
        def artifacts_deliveries(req, aid):
            row = self.ctx.db.query_one("SELECT * FROM artifacts WHERE id=?", (int(aid),))
            if not row:
                raise ApiError(404, "Artifact not found", "not_found")
            history = self.ctx.db.query(
                "SELECT * FROM delivery_history WHERE artifact_id=? OR artifact_sha256=? ORDER BY id",
                (row["id"], row["sha256"]),
            )
            for item in history:
                item["destination"] = self.ctx.db.loads(item.pop("destination_json", "{}"), {})
            return {"artifact": self.artifact_view(row), "deliveries": history}

        @r("GET", r"/api/artifacts/(?P<aid>\d+)/download")
        def artifacts_download(req, aid):
            row = self.ctx.db.query_one("SELECT * FROM artifacts WHERE id=?", (int(aid),))
            if not row:
                raise ApiError(404, "Artifact not found", "not_found")
            path = Path(row["path"])
            if not path.exists():
                raise ApiError(410, "Artifact file is missing", "gone")
            return FileResponse(path, row["filename"])

        @r("DELETE", r"/api/artifacts/(?P<aid>\d+)")
        def artifacts_delete(req, aid):
            row = self.ctx.db.query_one("SELECT * FROM artifacts WHERE id=?", (int(aid),))
            if not row:
                raise ApiError(404, "Artifact not found", "not_found")
            path = Path(row["path"])
            self.ctx.db.execute("DELETE FROM artifacts WHERE id=?", (int(aid),))
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            self.ctx.db.execute(
                "UPDATE profiles SET last_artifact_id=NULL WHERE last_artifact_id=?", (int(aid),)
            )
            return {"deleted": True, "id": int(aid)}

        @r("POST", r"/api/artifacts/(?P<aid>\d+)/deliver")
        def artifacts_deliver(req, aid):
            row = self.ctx.db.query_one("SELECT * FROM artifacts WHERE id=?", (int(aid),))
            if not row:
                raise ApiError(404, "Artifact not found", "not_found")
            job_id = self.ctx.runner.enqueue(
                kind="delivery", profile_id=row["profile_id"], artifact_id=row["id"], trigger="manual"
            )
            return 202, {"job_id": job_id}

        @r("POST", r"/api/uploads")
        def uploads_create(req):
            return self.save_upload(req)

        @r("GET", r"/api/settings")
        def settings_get(req):
            return self.settings_view()

        @r("PATCH", r"/api/settings")
        def settings_update(req):
            self.update_settings(req.json())
            return self.settings_view()

        @r("POST", r"/api/settings/telegram/test")
        def telegram_test(req):
            body = req.json()
            try:
                result = self.ctx.telegram.test(
                    chat_id=(body.get("chat_id") or "").strip() or None,
                    topic_id=(body.get("message_thread_id") or "").strip() or None,
                )
            except DeliveryError as exc:
                raise ApiError(502, str(exc), "telegram_error") from exc
            return {"ok": True, "result": result}

        @r("POST", r"/api/settings/token")
        def token_rotate(req):
            token = self.ctx.cfg.rotate_token()
            return {"token": token, "note": "Store this token now; it will not be shown again."}

    # -- lookup helpers --------------------------------------------------
    def get_profile(self, profile_id: int) -> dict:
        profile = self.ctx.db.query_one("SELECT * FROM profiles WHERE id=?", (profile_id,))
        if not profile:
            raise ApiError(404, "Profile not found", "not_found")
        return profile

    def profile_sources(self, profile: dict) -> list[dict]:
        ids = self.ctx.db.loads(profile.get("source_ids"), []) or []
        rows = self.ctx.db.query("SELECT * FROM sources ORDER BY id")
        if ids:
            wanted = {int(value) for value in ids if str(value).isdigit()}
            rows = [row for row in rows if row["id"] in wanted]
        else:
            rows = [row for row in rows if row["enabled"]]
        result = []
        for row in rows:
            catalog = self.ctx.sources.catalog(
                row["id"],
                profile.get("channel") or row["channel"],
                row.get("pinned_version"),
            )
            result.append({"row": row, "catalog": catalog})
        return result

    def _selection(self, profile: dict, source_rows: list[dict]) -> dict:
        package = profile["package"]
        mode = (profile.get("patch_mode") or "default").lower()
        stored = self.ctx.db.loads(profile.get("patch_selection"), {}) or {}
        stored_patches = stored.get("patches") if isinstance(stored, dict) else {}
        stored_patches = stored_patches if isinstance(stored_patches, dict) else {}
        selected = []
        disabled = []
        warnings = []
        missing = []
        allow_experimental = bool(profile.get("allow_experimental"))
        for source in source_rows:
            catalog = source["catalog"]
            if not catalog:
                continue
            row = source["row"]
            if mode == "custom":
                prefix = f"{row['id']}|"
                sub = {key[len(prefix):]: value for key, value in stored_patches.items() if key.startswith(prefix)}
                if not sub and len(source_rows) == 1:
                    sub = stored_patches
                result = custom_selection(catalog, package, {"patches": sub}, allow_experimental)
                missing.extend(result.get("missing") or [])
            else:
                result = default_selection(catalog, package, allow_experimental)
            warnings.extend(result.get("warnings") or [])
            for entry in result.get("selected") or []:
                entry = dict(entry)
                entry["source_id"] = row["id"]
                entry["source_name"] = row["name"]
                entry["bundle_version"] = (catalog or {}).get("bundle_version")
                selected.append(entry)
            for entry in result.get("disabled") or []:
                entry = dict(entry)
                entry["source_id"] = row["id"]
                disabled.append(entry)
        return {"selected": selected, "disabled": disabled, "warnings": warnings, "missing": missing}

    def profile_detail(self, profile: dict, summary: bool = False) -> dict:
        last_artifact = self.ctx.db.query_one(
            "SELECT * FROM artifacts WHERE profile_id=? ORDER BY created_at DESC, id DESC LIMIT 1",
            (profile["id"],),
        )
        last_job = self.ctx.db.query_one(
            "SELECT * FROM jobs WHERE profile_id=? ORDER BY id DESC LIMIT 1", (profile["id"],)
        )
        source_rows = self.profile_sources(profile)
        selection = self._selection(profile, source_rows)
        versions = []
        conflicts = []
        try:
            if selection["selected"]:
                versions, _ = allowed_versions(
                    selection["selected"], profile["package"], bool(profile.get("allow_experimental"))
                )
                conflicts = version_conflicts(
                    selection["selected"], profile["package"], bool(profile.get("allow_experimental"))
                )
        except Exception:
            pass
        latest_supported = versions[0] if versions else None
        update_available = False
        if latest_supported:
            last_version = profile.get("last_app_version")
            update_available = not last_version or version_key(latest_supported) > version_key(last_version)
        if profile.get("last_fingerprint") is None:
            update_available = True
        pending_deliveries = 0
        if last_artifact:
            pending_deliveries = self.ctx.db.query_one(
                "SELECT COUNT(*) AS n FROM deliveries WHERE artifact_id=? AND status!='sent'",
                (last_artifact["id"],),
            )["n"]
        data = {
            "id": profile["id"],
            "name": profile["name"],
            "package": profile["package"],
            "enabled": bool(profile["enabled"]),
            "source_ids": self.ctx.db.loads(profile.get("source_ids"), []) or [],
            "channel": profile["channel"],
            "pinned_version": profile.get("pinned_version"),
            "arch": profile.get("arch"),
            "provider_order": profile.get("provider_order") or "",
            "manual_apk_url": profile.get("manual_apk_url") or "",
            "patch_mode": profile.get("patch_mode"),
            "patch_selection": self.ctx.db.loads(profile.get("patch_selection"), {}) or {},
            "schedule": profile.get("schedule"),
            "schedule_time": profile.get("schedule_time"),
            "schedule_cron": profile.get("schedule_cron"),
            "timezone": profile.get("timezone"),
            "telegram_json": self.ctx.db.loads(profile.get("telegram_json"), []) or [],
            "retention_count": profile.get("retention_count"),
            "retention_days": profile.get("retention_days"),
            "allow_experimental": bool(profile.get("allow_experimental")),
            "next_run_at": profile.get("next_run_at"),
            "last_fingerprint": profile.get("last_fingerprint"),
            "last_build_at": profile.get("last_build_at"),
            "last_app_version": profile.get("last_app_version"),
            "last_bundle_version": profile.get("last_bundle_version"),
            "created_at": profile.get("created_at"),
            "updated_at": profile.get("updated_at"),
            "latest_supported": latest_supported,
            "supported_versions": versions[:20],
            "update_available": update_available,
            "patch_count": len(selection["selected"]),
            "warnings": selection["warnings"],
            "missing_patches": selection["missing"],
            "conflicts": conflicts,
            "source_count": len(source_rows),
            "sources": [
                {
                    "id": source["row"]["id"],
                    "name": source["row"]["name"],
                    "bundle_version": (source["catalog"] or {}).get("bundle_version"),
                    "ready": bool(source["catalog"]),
                }
                for source in source_rows
            ],
            "last_artifact": self.artifact_view(last_artifact) if last_artifact else None,
            "last_job": self.job_view(last_job, include_result=False) if last_job else None,
            "pending_deliveries": pending_deliveries,
            "job": self.job_view(last_job, include_result=False) if last_job and not summary else None,
        }
        return data

    def patches_catalog(self, profile: dict) -> dict:
        source_rows = self.profile_sources(profile)
        selection = self._selection(profile, source_rows)
        selected_ids = {(entry.get("source_id"), entry["key"]) for entry in selection["selected"]}
        package = profile["package"]
        patches = []
        sources = []
        package_info = None
        for source in source_rows:
            row = source["row"]
            catalog = source["catalog"]
            sources.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "bundle_version": (catalog or {}).get("bundle_version"),
                    "ready": bool(catalog),
                    "trusted": bool(row["trusted"]),
                    "enabled": bool(row["enabled"]),
                }
            )
            if not catalog:
                continue
            info = (catalog.get("packages") or {}).get(package)
            if info:
                package_info = package_info or {
                    "package": package,
                    "name": info.get("name"),
                    "apk_file_type": info.get("apk_file_type"),
                    "signatures": info.get("signatures") or [],
                }
            eligible = eligible_patches(catalog, package)
            keys = selection_keys(eligible)
            selected_map = {
                entry["key"]: entry
                for entry in selection["selected"]
                if entry.get("source_id") == row["id"]
            }
            for patch in eligible:
                local_key = keys.get(id(patch), patch["name"])
                key = f"{row['id']}|{local_key}"
                selected = key in selected_ids or local_key in selected_map
                entry = selected_map.get(local_key)
                values = {option["key"]: option.get("default") for option in patch.get("options") or []}
                if entry:
                    values.update(entry.get("options") or {})
                info = (patch.get("packages") or {}).get(package)
                patches.append(
                    {
                        "key": key,
                        "local_key": local_key,
                        "source_id": row["id"],
                        "source_name": row["name"],
                        "index": patch.get("index"),
                        "name": patch["name"],
                        "description": patch.get("description") or "",
                        "scope": "universal" if not patch.get("packages") else "package",
                        "default": bool(patch.get("default")),
                        "selected": bool(selected),
                        "options": patch.get("options") or [],
                        "options_values": values,
                        "targets": (info or {}).get("targets") or [],
                    }
                )
        patches.sort(key=lambda item: (item["source_id"], item["index"] if item["index"] is not None else 9999, item["name"]))
        return {
            "profile_id": profile["id"],
            "package": package,
            "mode": profile.get("patch_mode") or "default",
            "package_info": package_info,
            "sources": sources,
            "patches": patches,
            "selected_count": len(selection["selected"]),
            "warnings": selection["warnings"],
            "missing": selection["missing"],
            "needs_refresh": any(not source["ready"] for source in sources),
        }

    @staticmethod
    def artifact_view(row: dict | None) -> dict | None:
        if not row:
            return None
        return {
            "id": row["id"],
            "profile_id": row["profile_id"],
            "job_id": row.get("job_id"),
            "filename": row["filename"],
            "size": row["size"],
            "size_human": human_size(row["size"]),
            "sha256": row["sha256"],
            "package": row.get("package"),
            "app_version": row.get("app_version"),
            "bundle_version": row.get("bundle_version"),
            "arch": row.get("arch"),
            "cert_sha256": row.get("cert_sha256"),
            "created_at": row.get("created_at"),
            "download_url": f"/api/artifacts/{row['id']}/download",
            "deliveries": [],
        }

    def job_view(self, row: dict | None, include_result: bool = False) -> dict | None:
        if not row:
            return None
        result = self.ctx.db.loads(row.get("result_json"), {}) if include_result else None
        data = {
            "id": row["id"],
            "profile_id": row.get("profile_id"),
            "source_id": row.get("source_id"),
            "kind": row["kind"],
            "status": row["status"],
            "trigger": row.get("trigger"),
            "fingerprint": row.get("fingerprint"),
            "app_version": row.get("app_version"),
            "bundle_version": row.get("bundle_version"),
            "arch": row.get("arch"),
            "reason": row.get("reason"),
            "error": row.get("error"),
            "progress": row.get("progress"),
            "artifact_id": row.get("artifact_id"),
            "created_at": row.get("created_at"),
            "started_at": row.get("started_at"),
            "finished_at": row.get("finished_at"),
            "log_available": bool(row.get("log_path")),
        }
        if include_result:
            data["result"] = result
            if row.get("artifact_id"):
                artifact = self.ctx.db.query_one("SELECT * FROM artifacts WHERE id=?", (row["artifact_id"],))
                data["artifact"] = self.artifact_view(artifact)
                data["deliveries"] = self._deliveries(row["artifact_id"])
        return data

    def _deliveries(self, artifact_id: int) -> list[dict]:
        rows = self.ctx.db.query("SELECT * FROM deliveries WHERE artifact_id=? ORDER BY id", (artifact_id,))
        return [
            {
                "id": row["id"],
                "destination": self.ctx.db.loads(row["destination_json"], {}),
                "status": row["status"],
                "attempts": row["attempts"],
                "error": row["error"],
                "message_id": row.get("message_id"),
                "updated_at": row.get("updated_at"),
            }
            for row in rows
        ]

    def dashboard(self) -> dict:
        profiles = self.ctx.db.query("SELECT * FROM profiles ORDER BY name COLLATE NOCASE")
        recent_jobs = self.ctx.db.query("SELECT * FROM jobs ORDER BY id DESC LIMIT 12")
        sources = self.ctx.sources.list_sources()
        return {
            "profiles": [self.profile_detail(row, summary=True) for row in profiles],
            "jobs": self.ctx.runner.stats(),
            "recent_jobs": [self.job_view(row, include_result=False) for row in recent_jobs],
            "sources": [
                {
                    "id": source["id"],
                    "name": source["name"],
                    "bundle_version": source["bundle_version"],
                    "enabled": source["enabled"],
                    "trusted": source["trusted"],
                    "last_error": source["last_error"],
                }
                for source in sources
            ],
        }

    # -- profile writes --------------------------------------------------
    def _validate_profile(self, body: dict, existing: dict | None = None) -> dict:
        existing = dict(existing) if existing else None
        if existing:
            for key in ("source_ids", "patch_selection", "telegram_json"):
                if key in existing and isinstance(existing[key], str):
                    existing[key] = self.ctx.db.loads(existing[key], [] if key != "patch_selection" else {})

        def pick(key, default=None):
            return body[key] if key in body else (existing.get(key) if existing else default)

        name = str(pick("name", "") or "").strip()
        if not name:
            raise ApiError(400, "Profile name is required", "validation_error")
        package = str(pick("package", "") or "").strip()
        try:
            safe_package(package)
        except ValueError as exc:
            raise ApiError(400, str(exc), "validation_error") from exc
        source_ids = pick("source_ids", []) or []
        if not isinstance(source_ids, list):
            raise ApiError(400, "source_ids must be a list", "validation_error")
        source_ids = [int(value) for value in source_ids if str(value).isdigit()]
        for source_id in source_ids:
            if not self.ctx.db.query_one("SELECT id FROM sources WHERE id=?", (source_id,)):
                raise ApiError(400, f"Patch source {source_id} does not exist", "validation_error")
        channel = str(pick("channel", "stable") or "stable")
        if channel not in {"stable", "prerelease"}:
            raise ApiError(400, "channel must be stable or prerelease", "validation_error")
        arch = str(pick("arch", "arm64-v8a") or "arm64-v8a")
        if arch not in {"auto", "automatic", "universal"} and not parse_arch_prefs(arch):
            raise ApiError(400, "Invalid architecture selection", "validation_error")
        schedule = str(pick("schedule", "monthly") or "monthly")
        if schedule not in {"manual", "disabled", "daily", "weekly", "monthly", "cron"}:
            raise ApiError(400, "Invalid schedule", "validation_error")
        schedule_cron = str(pick("schedule_cron", "") or "").strip()
        if schedule == "cron":
            try:
                CronExpr(schedule_cron)
            except CronError as exc:
                raise ApiError(400, f"Invalid cron expression: {exc}", "validation_error") from exc
        schedule_time = str(pick("schedule_time", "04:00") or "04:00")
        timezone = str(pick("timezone", self.ctx.db.get_setting("timezone", "Europe/Rome")) or "Europe/Rome")
        try:
            ZoneInfo(timezone)
        except ZoneInfoNotFoundError as exc:
            raise ApiError(400, f"Unknown timezone: {timezone}", "validation_error") from exc
        telegram_json = pick("telegram_json", []) or []
        if not isinstance(telegram_json, list):
            raise ApiError(400, "telegram_json must be a list", "validation_error")
        cleaned_destinations = []
        for item in telegram_json:
            if isinstance(item, str):
                item = {"chat_id": item}
            if not isinstance(item, dict) or not str(item.get("chat_id") or "").strip():
                raise ApiError(400, "Each Telegram destination needs a chat_id", "validation_error")
            cleaned_destinations.append(
                {
                    "chat_id": str(item["chat_id"]).strip(),
                    **(
                        {"message_thread_id": str(item["message_thread_id"]).strip()}
                        if item.get("message_thread_id")
                        else {}
                    ),
                    **({"label": str(item["label"]).strip()} if item.get("label") else {}),
                }
            )
        patch_mode = str(pick("patch_mode", "default") or "default")
        if patch_mode not in {"default", "custom"}:
            raise ApiError(400, "patch_mode must be default or custom", "validation_error")
        patch_selection = pick("patch_selection", {}) or {}
        if not isinstance(patch_selection, dict):
            raise ApiError(400, "patch_selection must be an object", "validation_error")
        telegram_json = cleaned_destinations
        return {
            "name": name,
            "package": package,
            "enabled": 1 if pick("enabled", True) else 0,
            "source_ids": source_ids,
            "channel": channel,
            "pinned_version": str(pick("pinned_version", "") or "").strip() or None,
            "arch": arch,
            "provider_order": str(pick("provider_order", "") or "").strip(),
            "manual_apk_url": str(pick("manual_apk_url", "") or "").strip(),
            "patch_mode": patch_mode,
            "patch_selection": patch_selection,
            "schedule": schedule,
            "schedule_time": schedule_time,
            "schedule_cron": schedule_cron,
            "timezone": timezone,
            "telegram_json": telegram_json,
            "retention_count": max(1, min(50, int(pick("retention_count", 3) or 3))),
            "retention_days": max(0, min(3650, int(pick("retention_days", 180) or 180))),
            "allow_experimental": 1 if pick("allow_experimental", False) else 0,
        }

    def create_profile(self, body: dict) -> int:
        data = self._validate_profile(body)
        now = iso()
        data["created_at"] = now
        data["updated_at"] = now
        columns = [
            "name",
            "package",
            "enabled",
            "source_ids",
            "channel",
            "pinned_version",
            "arch",
            "provider_order",
            "manual_apk_url",
            "patch_mode",
            "patch_selection",
            "schedule",
            "schedule_time",
            "schedule_cron",
            "timezone",
            "telegram_json",
            "retention_count",
            "retention_days",
            "allow_experimental",
            "created_at",
            "updated_at",
        ]
        values = []
        for column in columns:
            value = data[column]
            if column in {"source_ids", "patch_selection", "telegram_json"}:
                value = self.ctx.db.dumps(value)
            values.append(value)
        profile_id = self.ctx.db.execute(
            f"INSERT INTO profiles({','.join(columns)}) VALUES({','.join('?' for _ in columns)})",
            tuple(values),
        )
        profile = self.get_profile(profile_id)
        next_value = next_run(profile, default_timezone=self.ctx.db.get_setting("timezone", "Europe/Rome"))
        if next_value:
            self.ctx.db.execute("UPDATE profiles SET next_run_at=? WHERE id=?", (next_value, profile_id))
        return profile_id

    def update_profile(self, profile_id: int, body: dict) -> None:
        existing = self.get_profile(profile_id)
        data = self._validate_profile(body, existing)
        now = iso()
        data["updated_at"] = now
        columns = [
            "name",
            "package",
            "enabled",
            "source_ids",
            "channel",
            "pinned_version",
            "arch",
            "provider_order",
            "manual_apk_url",
            "patch_mode",
            "patch_selection",
            "schedule",
            "schedule_time",
            "schedule_cron",
            "timezone",
            "telegram_json",
            "retention_count",
            "retention_days",
            "allow_experimental",
            "updated_at",
        ]
        values = []
        for column in columns:
            value = data[column]
            if column in {"source_ids", "patch_selection", "telegram_json"}:
                value = self.ctx.db.dumps(value)
            values.append(value)
        values.append(profile_id)
        self.ctx.db.execute(
            f"UPDATE profiles SET {', '.join(f'{column}=?' for column in columns)} WHERE id=?", tuple(values)
        )
        if any(key in body for key in ("schedule", "schedule_time", "schedule_cron", "timezone", "enabled")):
            profile = self.get_profile(profile_id)
            next_value = next_run(profile, default_timezone=self.ctx.db.get_setting("timezone", "Europe/Rome"))
            self.ctx.db.execute("UPDATE profiles SET next_run_at=? WHERE id=?", (next_value, profile_id))

    def bulk_action(self, kind: str, force: bool) -> tuple[int, dict]:
        profiles = self.ctx.db.query("SELECT * FROM profiles WHERE enabled=1 ORDER BY id")
        jobs = []
        errors = []
        for profile in profiles:
            try:
                job_id = self.ctx.runner.enqueue(
                    kind=kind, profile_id=profile["id"], trigger="manual", force=force
                )
                jobs.append({"profile_id": profile["id"], "job_id": job_id})
            except Exception as exc:
                errors.append({"profile_id": profile["id"], "error": redact(str(exc))})
        return 202, {"jobs": jobs, "errors": errors}

    # -- uploads ---------------------------------------------------------
    def save_upload(self, req: Request) -> tuple[int, dict]:
        if not req.content_length:
            raise ApiError(411, "Content-Length is required", "length_required")
        max_bytes = self.ctx.cfg.max_upload_mb * 1024 * 1024
        if req.content_length > max_bytes:
            raise ApiError(413, f"Upload exceeds {self.ctx.cfg.max_upload_mb} MB", "too_large")
        filename = safe_filename(req.header("X-Filename", "upload.apk"), "upload.apk")
        if not filename.lower().endswith((".apk", ".apkm", ".xapk", ".apks")):
            raise ApiError(400, "Upload must be an APK/APKM/XAPK/APKS file", "validation_error")
        upload_id = f"{uuid.uuid4().hex}_{filename}"
        path = self.ctx.cfg.uploads_dir / upload_id
        remaining = req.content_length
        with open(path, "wb") as out:
            while remaining > 0:
                block = req.rfile.read(min(1024 * 256, remaining))
                if not block:
                    break
                out.write(block)
                remaining -= len(block)
        os.chmod(path, 0o600)
        if remaining:
            path.unlink(missing_ok=True)
            raise ApiError(400, "Upload was truncated", "upload_truncated")
        return 201, {
            "upload_id": upload_id,
            "filename": filename,
            "size": path.stat().st_size,
            "sha256": sha256_file(path),
        }

    def upload_local_source(self, req: Request) -> tuple[int, dict]:
        result = self.save_upload(req)
        _, data = result
        upload_path = self.ctx.cfg.uploads_dir / data["upload_id"]
        local_dir = self.ctx.cfg.bundles_dir / "local"
        local_dir.mkdir(parents=True, exist_ok=True)
        target = local_dir / f"{uuid.uuid4().hex}_{data['filename']}"
        os.replace(upload_path, target)
        relative = str(target.relative_to(self.ctx.cfg.data_dir))
        source = self.ctx.sources.create(
            name=req.header("X-Source-Name", data["filename"]),
            kind="local",
            url=relative,
            trusted=True,
            refresh=False,
        )
        job_id = self.ctx.runner.enqueue(
            kind="source_refresh", source_id=source["id"], trigger="manual"
        )
        return 201, {"source": source, "job_id": job_id}

    # -- settings --------------------------------------------------------
    def settings_view(self) -> dict:
        settings = self.ctx.db.settings()
        token = settings.get("telegram_token", "") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
        public = {key: value for key, value in settings.items() if key != "telegram_token"}
        public.update(
            {
                "telegram_token_set": bool(token),
                "keystore_ready": bool(self.ctx.pipeline.keystore),
                "keystore_sha256": self.ctx.pipeline.keystore.sha256 if self.ctx.pipeline.keystore else None,
                "cli_version": self.ctx.pipeline.cli_version,
                "data_dir": str(self.ctx.cfg.data_dir),
                "version": VERSION,
            }
        )
        return {"settings": public}

    def update_settings(self, body: dict) -> None:
        allowed = {
            "timezone",
            "default_schedule",
            "default_schedule_time",
            "telegram_enabled",
            "telegram_chat_id",
            "telegram_api_base",
            "telegram_topic_id",
            "providers",
            "source_refresh_hours",
            "max_download_mb",
            "build_timeout_seconds",
            "retention_count",
            "retention_days",
            "allow_private_urls",
            "java_opts",
        }
        integer_fields = {
            "source_refresh_hours": (1, 720),
            "max_download_mb": (1, 4096),
            "build_timeout_seconds": (60, 21600),
            "retention_count": (1, 50),
            "retention_days": (0, 3650),
        }
        boolean_fields = {"telegram_enabled", "allow_private_urls"}
        for key, value in body.items():
            if key == "telegram_token":
                self.ctx.db.set_setting("telegram_token", str(value or "").strip())
                continue
            if key not in allowed:
                continue
            if key in boolean_fields:
                value = "1" if value in {True, 1, "1", "true", "on", "yes"} else "0"
            elif key in integer_fields:
                low, high = integer_fields[key]
                try:
                    value = str(max(low, min(high, int(value))))
                except (TypeError, ValueError):
                    raise ApiError(400, f"{key} must be an integer", "validation_error")
            elif key == "timezone":
                try:
                    ZoneInfo(str(value))
                except ZoneInfoNotFoundError as exc:
                    raise ApiError(400, f"Unknown timezone: {value}", "validation_error") from exc
                value = str(value)
            elif key == "providers":
                names = [part.strip() for part in str(value).split(",") if part.strip()]
                if any(name not in {"archive_org", "apkpure", "apkmirror"} for name in names):
                    raise ApiError(400, "Unknown provider in list", "validation_error")
                value = ",".join(dict.fromkeys(names))
            self.ctx.db.set_setting(key, str(value))

    # -- dispatch --------------------------------------------------------
    def dispatch(self, req: Request) -> tuple[int, Any]:
        for method, pattern, func, auth in self.routes:
            if method != req.method:
                continue
            match = pattern.match(req.path)
            if not match:
                continue
            if auth and not self._authorized(req):
                raise ApiError(401, "Unauthorized", "unauthorized")
            try:
                result = func(req, **match.groupdict())
            except BusyError as exc:
                raise ApiError(409, str(exc), "busy") from exc
            if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], int):
                return result
            return 200, result
        raise ApiError(404, "Not found", "not_found")

    def _authorized(self, req: Request) -> bool:
        token = ""
        header = req.header("Authorization")
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
        if not token:
            token = req.header("X-API-Token")
        return bool(token) and hmac.compare_digest(token, self.ctx.cfg.token)

    # -- static ----------------------------------------------------------
    def static_response(self, path: str):
        if path in {"/", "/index.html"}:
            file = STATIC_DIR / "index.html"
            content_type = "text/html; charset=utf-8"
        elif path == "/app.js":
            file = STATIC_DIR / "app.js"
            content_type = "application/javascript; charset=utf-8"
        elif path == "/style.css":
            file = STATIC_DIR / "style.css"
            content_type = "text/css; charset=utf-8"
        elif path == "/favicon.svg":
            file = STATIC_DIR / "favicon.svg"
            content_type = "image/svg+xml"
        else:
            return None
        if not file.exists():
            return None
        return 200, file.read_bytes(), content_type


class PatchDeckHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, ctx: AppContext):
        self.ctx = ctx
        super().__init__(address, handler)


def make_handler(api: Api):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = f"PatchDeck/{VERSION}"
        sys_version = ""

        def log_message(self, fmt, *args):
            log.debug("%s - %s", self.client_address[0], fmt % args)

        def _client_ip(self) -> str:
            return self.client_address[0] if self.client_address else ""

        def _handle(self, method: str):
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            if method == "GET" and not path.startswith("/api/"):
                static = api.static_response(path)
                if static:
                    status, data, content_type = static
                    self._send_bytes(status, data, content_type, cache=True)
                    return
            content_type = self.headers.get("Content-Type", "") or ""
            content_length = 0
            try:
                content_length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                content_length = 0
            body = b""
            is_raw_upload = method == "POST" and path in {"/api/uploads", "/api/sources/upload"}
            if method in {"POST", "PATCH", "PUT"} and not is_raw_upload and content_length:
                if content_length > api.ctx.cfg.max_json_body:
                    self._send_error(413, "JSON body too large", "too_large")
                    return
                body = self.rfile.read(content_length)
            req = Request(
                method=method,
                path=path,
                query=query,
                headers=self.headers,
                body=body,
                rfile=self.rfile,
                content_length=content_length,
                client_ip=self._client_ip(),
            )
            try:
                status, payload = api.dispatch(req)
            except ApiError as exc:
                self._send_error(exc.status, exc.message, exc.code)
                return
            except Exception:
                log.exception("Unhandled API error")
                self._send_error(500, "Internal server error", "internal_error")
                return
            if isinstance(payload, FileResponse):
                self._send_file(payload)
            elif isinstance(payload, bytes):
                self._send_bytes(status, payload, "application/octet-stream")
            else:
                self._send_json(status, payload)

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def do_PATCH(self):
            self._handle("PATCH")

        def do_DELETE(self):
            self._handle("DELETE")

        def _common_headers(self):
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                "script-src 'self'; connect-src 'self'; frame-ancestors 'none'",
            )

        def _send_json(self, status: int, payload):
            data = json.dumps(payload, ensure_ascii=False, sort_keys=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self._common_headers()
            self.end_headers()
            try:
                self.wfile.write(data)
            except BrokenPipeError:
                pass

        def _send_bytes(self, status: int, data: bytes, content_type: str, cache: bool = False):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache" if cache else "no-store")
            self._common_headers()
            self.end_headers()
            try:
                self.wfile.write(data)
            except BrokenPipeError:
                pass

        def _send_error(self, status: int, message: str, code: str = "error"):
            self._send_json(status, {"error": {"code": code, "message": message}})

        def _send_file(self, response: FileResponse):
            path = response.path
            try:
                size = path.stat().st_size
            except OSError:
                self._send_error(404, "File not found", "not_found")
                return
            self.send_response(200)
            self.send_header("Content-Type", response.content_type)
            self.send_header("Content-Length", str(size))
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{response.filename.replace(chr(34), "_")}"',
            )
            self.send_header("Cache-Control", "no-store")
            self._common_headers()
            self.end_headers()
            try:
                with open(path, "rb") as fh:
                    while True:
                        block = fh.read(1024 * 256)
                        if not block:
                            break
                        self.wfile.write(block)
            except (BrokenPipeError, ConnectionResetError):
                pass

    return Handler


def create_server(api: Api) -> PatchDeckHTTPServer:
    return PatchDeckHTTPServer(
        (api.ctx.cfg.bind, api.ctx.cfg.port),
        make_handler(api),
        api.ctx,
    )
