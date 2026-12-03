"""Patch source resolution: GitHub, GitLab, metadata URLs, local bundles."""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
from pathlib import Path

from .config import Config
from .db import Database
from .metadata import catalog_packages, normalize_catalog
from .patcher import MorpheCli, read_mpp_manifest
from .util import (
    atomic_json,
    download_file,
    ensure_under,
    http_bytes,
    http_json,
    iso,
    parse_iso,
    safe_filename,
    sha256_file,
    utc_now,
    version_key,
)


class SourceError(RuntimeError):
    pass


OFFICIAL_NAME = "Morphe Patches"
OFFICIAL_URL = "MorpheApp/morphe-patches"


def parse_github_repo(value: str) -> str:
    value = (value or "").strip()
    value = re.sub(r"^git@github\.com:", "", value)
    if value.startswith("http://") or value.startswith("https://"):
        parsed = urllib.parse.urlparse(value)
        parts = [part for part in parsed.path.split("/") if part]
    else:
        parts = [part for part in value.split("/") if part]
    if len(parts) < 2:
        raise SourceError("Expected a GitHub repository such as owner/repo")
    owner, repo = parts[0], parts[1]
    repo = repo[:-4] if repo.endswith(".git") else repo
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(r"[A-Za-z0-9_.-]+", repo):
        raise SourceError("Invalid GitHub repository path")
    return f"{owner}/{repo}"


def parse_gitlab_repo(value: str) -> str:
    value = (value or "").strip()
    if value.startswith("http://") or value.startswith("https://"):
        parsed = urllib.parse.urlparse(value)
        path = parsed.path.strip("/")
    else:
        path = value.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if path.count("/") < 1:
        raise SourceError("Expected a GitLab project such as group/project")
    return path


def _github_headers() -> dict:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    token = os.environ.get("PATCHDECK_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _asset_digest(asset: dict) -> str | None:
    digest = asset.get("digest") or ""
    if digest.startswith("sha256:"):
        return digest.split(":", 1)[1].lower()
    return None


def _choose_bundle_asset(assets: list[dict]) -> dict | None:
    candidates = [
        asset
        for asset in assets
        if re.search(r"\.(mpp|rvp)$", asset.get("name", ""), re.I)
        and not asset.get("name", "").lower().endswith((".sha256", ".sig"))
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda asset: (0 if "patches" in asset.get("name", "").lower() else 1, asset.get("size", 0)))
    return candidates[0]


def _choose_metadata_asset(assets: list[dict]) -> dict | None:
    for asset in assets:
        if asset.get("name", "").lower() == "patches-list.json":
            return asset
    return None


class SourceManager:
    def __init__(self, cfg: Config, db: Database, cli: MorpheCli):
        self.cfg = cfg
        self.db = db
        self.cli = cli
        self.ensure_official_source()

    # -- persistence -----------------------------------------------------
    def ensure_official_source(self) -> None:
        existing = self.db.query_one("SELECT id FROM sources WHERE url=? AND kind='github'", (OFFICIAL_URL,))
        if existing:
            return
        now = iso()
        self.db.execute(
            "INSERT INTO sources(name,kind,url,channel,enabled,trusted,variants_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (OFFICIAL_NAME, "github", OFFICIAL_URL, "stable", 1, 1, "{}", now, now),
        )

    def list_sources(self) -> list[dict]:
        return [self.view(row) for row in self.db.query("SELECT * FROM sources ORDER BY id")]

    def get_row(self, source_id: int) -> dict:
        row = self.db.query_one("SELECT * FROM sources WHERE id=?", (source_id,))
        if not row:
            raise SourceError("Patch source not found")
        return row

    def create(
        self,
        *,
        name: str,
        kind: str,
        url: str,
        channel: str = "stable",
        pinned_version: str | None = None,
        trusted: bool = False,
        enabled: bool = True,
        refresh: bool = True,
    ) -> dict:
        kind = kind.lower()
        if kind not in {"github", "gitlab", "metadata", "local"}:
            raise SourceError("Source kind must be github, gitlab, metadata or local")
        if channel not in {"stable", "prerelease"}:
            raise SourceError("Channel must be stable or prerelease")
        if kind == "github":
            url = parse_github_repo(url)
        elif kind == "gitlab":
            url = parse_gitlab_repo(url)
        elif kind == "metadata":
            if not url.startswith(("http://", "https://")):
                raise SourceError("Metadata URL must be http(s)")
        elif kind == "local":
            candidate = Path(url)
            if not candidate.is_absolute():
                candidate = self.cfg.data_dir / candidate
            path = ensure_under(candidate, self.cfg.data_dir)
            if not path.exists() or path.suffix.lower() not in {".mpp", ".rvp"}:
                raise SourceError("Local source must point to an existing .mpp/.rvp under the data directory")
            url = str(path.relative_to(self.cfg.data_dir))
        now = iso()
        source_id = self.db.execute(
            "INSERT INTO sources(name,kind,url,channel,pinned_version,enabled,trusted,variants_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                name.strip() or url,
                kind,
                url,
                channel,
                pinned_version or None,
                1 if enabled else 0,
                1 if trusted else 0,
                "{}",
                now,
                now,
            ),
        )
        if refresh:
            try:
                self.refresh(source_id, force=True)
            except SourceError:
                pass
        return self.view(self.get_row(source_id))

    def update(self, source_id: int, fields: dict) -> dict:
        row = self.get_row(source_id)
        allowed = {"name", "channel", "pinned_version", "enabled", "trusted"}
        updates = []
        params = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "channel" and value not in {"stable", "prerelease"}:
                raise SourceError("Channel must be stable or prerelease")
            if key in {"enabled", "trusted"}:
                value = 1 if value else 0
            if key == "pinned_version":
                value = (value or "").strip() or None
            if key == "name":
                value = (value or "").strip() or row["name"]
            updates.append(f"{key}=?")
            params.append(value)
        if updates:
            updates.append("updated_at=?")
            params.append(iso())
            params.append(source_id)
            self.db.execute(f"UPDATE sources SET {', '.join(updates)} WHERE id=?", tuple(params))
        return self.view(self.get_row(source_id))

    def delete(self, source_id: int) -> None:
        row = self.get_row(source_id)
        self.db.execute("DELETE FROM sources WHERE id=?", (source_id,))
        # Bundle cache is intentionally left in place: it may be referenced by
        # a running job or by source history. A maintenance sweep removes
        # unreferenced files later.

    def view(self, row: dict) -> dict:
        variants = self.db.loads(row.get("variants_json"), {}) or {}
        preferred = self._pick_variant(variants, row.get("channel") or "stable", row.get("pinned_version"))
        metadata = preferred.get("metadata") if preferred else None
        packages = metadata.get("packages") if metadata else {}
        return {
            "id": row["id"],
            "name": row["name"],
            "kind": row["kind"],
            "url": row["url"],
            "channel": row["channel"],
            "pinned_version": row["pinned_version"],
            "enabled": bool(row["enabled"]),
            "trusted": bool(row["trusted"]),
            "bundle_version": (preferred or {}).get("bundle_version"),
            "bundle_name": (preferred or {}).get("bundle_name"),
            "patcher_version": (preferred or {}).get("patcher_version"),
            "bundle_sha256": (preferred or {}).get("bundle_sha256"),
            "release_url": (preferred or {}).get("release_url"),
            "fetched_at": (preferred or {}).get("fetched_at"),
            "last_error": row.get("last_error"),
            "patch_count": (metadata or {}).get("patch_count", 0),
            "package_count": len(packages or {}),
            "packages": catalog_packages(metadata) if metadata else [],
        }

    def _pick_variant(self, variants: dict, channel: str, pin: str | None) -> dict | None:
        key = self.variant_key(channel, pin)
        if key in variants:
            return variants[key]
        if pin:
            return None
        return variants.get(channel) or (next(iter(variants.values())) if variants else None)

    @staticmethod
    def variant_key(channel: str, pin: str | None) -> str:
        return f"{channel}@{pin}" if pin else channel

    def catalog(self, source_id: int, channel: str = "stable", pin: str | None = None) -> dict | None:
        row = self.get_row(source_id)
        variants = self.db.loads(row.get("variants_json"), {}) or {}
        variant = self._pick_variant(variants, channel, pin)
        return (variant or {}).get("metadata")

    # -- refresh ---------------------------------------------------------
    def ensure(
        self,
        source_id: int,
        *,
        channel: str | None = None,
        pin: str | None = None,
        max_age_hours: int | None = None,
    ) -> dict:
        row = self.get_row(source_id)
        channel = channel or row["channel"] or "stable"
        pin = pin if pin is not None else row["pinned_version"]
        variants = self.db.loads(row.get("variants_json"), {}) or {}
        variant = self._pick_variant(variants, channel, pin)
        if variant:
            fetched = parse_iso(variant.get("fetched_at"))
            age_hours = (utc_now() - fetched).total_seconds() / 3600 if fetched else 1e9
            max_age = max_age_hours if max_age_hours is not None else self.db.get_int(
                "source_refresh_hours", self.cfg.source_refresh_hours
            )
            if age_hours <= max_age:
                return variant
        try:
            return self.refresh(source_id, force=False, channel=channel, pin=pin)
        except SourceError as exc:
            if variant and variant.get("metadata"):
                stale = dict(variant)
                stale["stale_error"] = str(exc)
                return stale
            raise

    def refresh(
        self,
        source_id: int,
        *,
        force: bool = False,
        channel: str | None = None,
        pin: str | None = None,
    ) -> dict:
        row = self.get_row(source_id)
        channel = channel or row["channel"] or "stable"
        pin = pin if pin is not None else row["pinned_version"]
        key = self.variant_key(channel, pin)
        variants = self.db.loads(row.get("variants_json"), {}) or {}
        existing = variants.get(key)
        try:
            if row["kind"] == "local":
                variant = self._refresh_local(row)
            elif row["kind"] == "github":
                variant = self._refresh_github(row, channel, pin, existing, force)
            elif row["kind"] == "gitlab":
                variant = self._refresh_gitlab(row, channel, pin, existing, force)
            elif row["kind"] == "metadata":
                variant = self._refresh_metadata(row, channel, pin, existing, force)
            else:
                raise SourceError(f"Unsupported source kind {row['kind']}")
            variants[key] = variant
            self.db.execute(
                "UPDATE sources SET variants_json=?, last_error=NULL, updated_at=? WHERE id=?",
                (self.db.dumps(variants), iso(), source_id),
            )
            return variant
        except Exception as exc:
            message = str(exc)[:1000]
            self.db.execute(
                "UPDATE sources SET last_error=?, updated_at=? WHERE id=?",
                (message, iso(), source_id),
            )
            if isinstance(exc, SourceError):
                raise
            raise SourceError(message) from exc

    def _refresh_local(self, row: dict) -> dict:
        path = ensure_under(self.cfg.data_dir / row["url"], self.cfg.data_dir)
        if not path.exists():
            raise SourceError(f"Local bundle missing: {row['url']}")
        return self._catalog_for_bundle(
            source=row,
            bundle_path=path,
            bundle_version="",
            release_url="",
            channel="local",
            expected_sha=None,
            metadata_json=None,
            fetched_at=iso(),
        )

    def _refresh_github(self, row: dict, channel: str, pin: str | None, existing: dict | None, force: bool = False) -> dict:
        repo = parse_github_repo(row["url"])
        release = self._github_release(repo, channel, pin)
        tag = release.get("tag_name") or ""
        assets = release.get("assets") or []
        bundle_asset = _choose_bundle_asset(assets)
        if not bundle_asset:
            raise SourceError(f"Release {tag} has no .mpp/.rvp asset")
        metadata_json = self._fetch_github_metadata(repo, tag, assets)
        bundle_url = bundle_asset.get("browser_download_url")
        expected_sha = _asset_digest(bundle_asset)
        return self._download_and_catalog(
            source=row,
            bundle_url=bundle_url,
            bundle_name=bundle_asset.get("name") or "patches.mpp",
            expected_sha=expected_sha,
            bundle_version=(metadata_json or {}).get("version") or tag.lstrip("v"),
            release_url=release.get("html_url") or "",
            channel=channel,
            metadata_json=metadata_json,
            force=force,
        )

    def _fetch_github_metadata(self, repo: str, tag: str, assets: list[dict]) -> dict | None:
        metadata_asset = _choose_metadata_asset(assets)
        if metadata_asset:
            try:
                _, _, data = http_bytes(
                    metadata_asset["browser_download_url"],
                    max_bytes=12 * 1024 * 1024,
                    timeout=60,
                    headers=_github_headers(),
                )
                return json.loads(data.decode("utf-8"))
            except Exception:
                pass
        for ref in (tag, "main", "master"):
            if not ref:
                continue
            url = f"https://raw.githubusercontent.com/{repo}/{ref}/patches-list.json"
            try:
                _, _, data = http_bytes(url, max_bytes=12 * 1024 * 1024, timeout=60)
                return json.loads(data.decode("utf-8"))
            except Exception:
                continue
        return None

    def _github_release(self, repo: str, channel: str, pin: str | None) -> dict:
        headers = _github_headers()
        if pin:
            tags = [pin] if pin.startswith("v") else [f"v{pin}", pin]
            last_error = None
            for tag in tags:
                try:
                    return http_json(
                        f"https://api.github.com/repos/{repo}/releases/tags/{urllib.parse.quote(tag)}",
                        headers=headers,
                        timeout=60,
                        max_bytes=8 * 1024 * 1024,
                    )
                except Exception as exc:
                    last_error = exc
            raise SourceError(f"Could not find release {pin} in {repo}: {last_error}")
        releases = http_json(
            f"https://api.github.com/repos/{repo}/releases?per_page=50",
            headers=headers,
            timeout=60,
            max_bytes=12 * 1024 * 1024,
        )
        if not isinstance(releases, list):
            raise SourceError(f"Unexpected GitHub response for {repo}")
        usable = [
            release
            for release in releases
            if not release.get("draft")
            and (bool(release.get("prerelease")) if channel == "prerelease" else not release.get("prerelease"))
        ]
        if not usable:
            raise SourceError(f"No {channel} release found in {repo}")
        usable.sort(key=lambda release: parse_iso(release.get("published_at")) or utc_now(), reverse=True)
        return usable[0]

    def _refresh_gitlab(self, row: dict, channel: str, pin: str | None, existing: dict | None, force: bool = False) -> dict:
        project = parse_gitlab_repo(row["url"])
        encoded = urllib.parse.quote(project, safe="")
        if pin:
            release = http_json(
                f"https://gitlab.com/api/v4/projects/{encoded}/releases/{urllib.parse.quote(pin)}",
                timeout=60,
                max_bytes=8 * 1024 * 1024,
            )
        else:
            releases = http_json(
                f"https://gitlab.com/api/v4/projects/{encoded}/releases?per_page=50",
                timeout=60,
                max_bytes=12 * 1024 * 1024,
            )
            if not isinstance(releases, list):
                raise SourceError(f"Unexpected GitLab response for {project}")
            releases = [release for release in releases if not release.get("upcoming_release")]
            if not releases:
                raise SourceError(f"No releases found in {project}")
            # GitLab has no stable/prerelease flag in the releases API. Prefer
            # tags without a -dev/-rc suffix for stable.
            if channel == "stable":
                stable = [
                    release
                    for release in releases
                    if not re.search(r"-(dev|rc|beta|alpha)", release.get("tag_name", ""), re.I)
                ]
                releases = stable or releases
            release = releases[0]
        tag = release.get("tag_name") or ""
        links = (release.get("assets") or {}).get("links") or []
        bundle_links = [link for link in links if re.search(r"\.(mpp|rvp)$", link.get("url", ""), re.I)]
        if not bundle_links:
            raise SourceError(f"GitLab release {tag} has no .mpp/.rvp asset link")
        bundle_url = bundle_links[0]["url"]
        metadata_json = None
        for ref in (tag, "main", "master"):
            try:
                _, _, data = http_bytes(
                    f"https://gitlab.com/{project}/-/raw/{ref}/patches-list.json",
                    max_bytes=12 * 1024 * 1024,
                    timeout=60,
                )
                metadata_json = json.loads(data.decode("utf-8"))
                break
            except Exception:
                continue
        return self._download_and_catalog(
            source=row,
            bundle_url=bundle_url,
            bundle_name=safe_filename(urllib.parse.urlparse(bundle_url).path, "patches.mpp"),
            expected_sha=None,
            bundle_version=(metadata_json or {}).get("version") or tag.lstrip("v"),
            release_url=release.get("_links", {}).get("self") or "",
            channel=channel,
            metadata_json=metadata_json,
            force=force,
        )

    def _refresh_metadata(self, row: dict, channel: str, pin: str | None, existing: dict | None, force: bool = False) -> dict:
        data = http_json(row["url"], timeout=60, max_bytes=12 * 1024 * 1024)
        if not isinstance(data, dict):
            raise SourceError("Metadata URL did not return a JSON object")
        bundle_url = data.get("download_url") or data.get("bundle_url")
        version = str(data.get("version") or "")
        if pin and version and version != pin.lstrip("v"):
            raise SourceError(f"Metadata describes version {version}, not pinned {pin}")
        metadata_json = data if isinstance(data.get("patches"), list) else None
        if not bundle_url:
            if metadata_json:
                raise SourceError("Metadata contains patches but no download_url for the .mpp bundle")
            raise SourceError("Metadata has no download_url")
        return self._download_and_catalog(
            source=row,
            bundle_url=bundle_url,
            bundle_name=safe_filename(urllib.parse.urlparse(bundle_url).path, "patches.mpp"),
            expected_sha=None,
            bundle_version=version or "unknown",
            release_url=row["url"],
            channel=channel,
            metadata_json=metadata_json,
            force=force,
        )

    def _download_and_catalog(
        self,
        *,
        source: dict,
        bundle_url: str,
        bundle_name: str,
        expected_sha: str | None,
        bundle_version: str,
        release_url: str,
        channel: str,
        metadata_json: dict | None,
        force: bool = False,
    ) -> dict:
        source_dir = self.cfg.bundles_dir / f"source-{source['id']}"
        source_dir.mkdir(parents=True, exist_ok=True)
        target = source_dir / f"{safe_filename(bundle_version or 'bundle', 'bundle')}-{safe_filename(bundle_name, 'patches.mpp')}"
        existing_sha = sha256_file(target) if target.exists() else None
        if target.exists() and not force and (expected_sha is None or existing_sha == expected_sha):
            pass
        else:
            tmp = target.with_suffix(target.suffix + ".download")
            last_error = None
            for attempt in range(3):
                try:
                    download_file(
                        bundle_url,
                        tmp,
                        timeout=180,
                        max_bytes=200 * 1024 * 1024,
                        allow_private=self.db.get_bool("allow_private_urls", False),
                    )
                    break
                except Exception as exc:
                    last_error = exc
                    tmp.unlink(missing_ok=True)
                    if attempt == 2:
                        raise
                    time.sleep(2 * (attempt + 1))
            else:
                raise SourceError(f"Bundle download failed: {last_error}")
            actual = sha256_file(tmp)
            if expected_sha and actual != expected_sha:
                tmp.unlink(missing_ok=True)
                raise SourceError(f"Bundle digest mismatch: expected {expected_sha}, got {actual}")
            os.replace(tmp, target)
        sha = sha256_file(target)
        if expected_sha and sha != expected_sha:
            raise SourceError(f"Bundle digest mismatch: expected {expected_sha}, got {sha}")
        return self._catalog_for_bundle(
            source=source,
            bundle_path=target,
            bundle_version=bundle_version,
            release_url=release_url,
            channel=channel,
            expected_sha=sha,
            metadata_json=metadata_json,
            fetched_at=iso(),
        )

    def _catalog_for_bundle(
        self,
        *,
        source: dict,
        bundle_path: Path,
        bundle_version: str,
        release_url: str,
        channel: str,
        expected_sha: str | None,
        metadata_json: dict | None,
        fetched_at: str,
    ) -> dict:
        manifest = read_mpp_manifest(bundle_path)
        manifest_version = manifest.get("Version") or ""
        version = manifest_version or bundle_version or "unknown"
        parsed = self.cli.list_patches(bundle_path)
        catalog = normalize_catalog(
            bundle_version=version,
            bundle_name=manifest.get("Name") or source["name"],
            patcher_version=manifest.get("Patcher-Version") or "",
            bundle_sha256=sha256_file(bundle_path),
            bundle_path=str(bundle_path),
            release_url=release_url,
            channel=channel,
            json_metadata=metadata_json,
            parsed_patches=parsed,
            generated_at=fetched_at,
        )
        catalog["source_file"] = bundle_path.name
        catalog["manifest"] = {
            key: manifest.get(key)
            for key in ("Name", "Version", "Patcher-Version", "Source", "License", "Author", "Description")
            if manifest.get(key)
        }
        return {
            "bundle_version": version,
            "bundle_name": catalog["bundle_name"],
            "patcher_version": catalog["patcher_version"],
            "bundle_path": str(bundle_path),
            "bundle_sha256": catalog["bundle_sha256"],
            "release_url": release_url,
            "channel": channel,
            "fetched_at": fetched_at,
            "metadata": catalog,
        }
