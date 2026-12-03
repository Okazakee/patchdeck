"""APK discovery and download providers.

Providers are deliberately small and replaceable:
  * archive_org - the j-hc APK mirror, a stable public archive used by
    revanced-magisk-module and other builders.
  * apkpure     - APKPure's curl-friendly download endpoints.
  * direct      - a user-supplied URL or uploaded file (handled by the pipeline).

APKMirror is not implemented: from a datacenter IP it returns HTTP 403 and
requires a browser solver, which would violate the "no browser automation as a
mandatory dependency" constraint.
"""
from __future__ import annotations

import html
import json
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .db import Database
from .util import download_file, http_json, human_size, iso, sort_versions

CHROME_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)
ARCHIVE_ITEM = "jhc-apks"
ARCHIVE_BASE = f"https://archive.org/download/{ARCHIVE_ITEM}/"
APKPURE_BASE = "https://apkpure.net"
APKPURE_DL = "https://d.apkpure.com"

KNOWN_ABIS = ("arm64-v8a", "armeabi-v7a", "armeabi", "x86_64", "x86")


class ProviderError(RuntimeError):
    pass


@dataclass
class Candidate:
    provider: str
    package: str
    version: str
    version_code: int | None
    arch: str | None
    url: str
    filename: str
    kind: str = "apk"
    size: int | None = None
    headers: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "provider": self.provider,
            "package": self.package,
            "version": self.version,
            "version_code": self.version_code,
            "arch": self.arch,
            "url": self.url,
            "filename": self.filename,
            "kind": self.kind,
            "size": self.size,
        }


def parse_arch_prefs(value: str | None) -> list[str]:
    value = (value or "arm64-v8a").strip().lower()
    if value in {"auto", "automatic"}:
        return ["arm64-v8a", "armeabi-v7a", "x86_64", "x86"]
    if value == "universal":
        return []
    parts = [part.strip() for part in value.split(",") if part.strip()]
    return [part for part in parts if part in KNOWN_ABIS]


def _arch_rank(arch: str | None, prefs: list[str]) -> int:
    if not prefs:
        return 0
    if arch in prefs:
        return prefs.index(arch)
    if arch in {None, "", "all", "universal"}:
        return len(prefs)
    return len(prefs) + 1


class ArchiveOrgProvider:
    name = "archive_org"
    metadata_url = f"https://archive.org/metadata/{ARCHIVE_ITEM}"

    def __init__(self):
        self._files: list[dict] | None = None
        self._fetched = 0.0

    def _load(self) -> list[dict]:
        if self._files is not None and time.time() - self._fetched < 600:
            return self._files
        data = http_json(self.metadata_url, timeout=60, max_bytes=16 * 1024 * 1024)
        self._files = data.get("files") or []
        self._fetched = time.time()
        return self._files

    def find(self, package: str, versions: set[str] | None, arch_prefs: list[str]) -> list[Candidate]:
        candidates = []
        for entry in self._load():
            name = entry.get("name") or ""
            if not name.startswith(f"apks/{package}/"):
                continue
            filename = name.rsplit("/", 1)[-1]
            prefix = f"{package}-"
            if not filename.startswith(prefix):
                continue
            stem, dot, ext = filename.rpartition(".")
            if not dot or ext.lower() not in {"apk", "apkm", "xapk", "apks"}:
                continue
            rest = stem[len(prefix):]
            version = None
            arch_value = None
            for arch_candidate in sorted(KNOWN_ABIS, key=len, reverse=True):
                if rest.endswith("-" + arch_candidate):
                    version = rest[: -(len(arch_candidate) + 1)]
                    arch_value = arch_candidate
                    break
            if version is None and rest.endswith("-all"):
                version = rest[: -len("-all")]
                arch_value = None
            if version is None:
                continue
            if versions is not None and version not in versions:
                continue
            candidates.append(
                Candidate(
                    provider=self.name,
                    package=package,
                    version=version,
                    version_code=None,
                    arch=arch_value,
                    url=ARCHIVE_BASE + urllib.parse.quote(name, safe="/"),
                    filename=filename,
                    kind="bundle" if ext.lower() in {"apkm", "xapk", "apks"} else "apk",
                    size=int(entry.get("size") or 0) or None,
                )
            )
        candidates.sort(key=lambda c: (_arch_rank(c.arch, arch_prefs),))
        return candidates


class ApkPureProvider:
    name = "apkpure"

    def __init__(self):
        self._cache: dict[str, tuple[float, list[dict]]] = {}
        self._slugs: dict[str, str] = {}

    def _slug_for(self, package: str, app_name: str | None) -> str:
        if package in self._slugs:
            return self._slugs[package]
        guessed = None
        if app_name:
            guessed = re.sub(r"[^a-z0-9]+", "-", app_name.lower()).strip("-")
        # Also try the last package segment; APKPure often uses the app slug.
        fallback = package.rsplit(".", 1)[-1]
        for slug in [guessed, fallback]:
            if slug:
                self._slugs[package] = slug
                return slug
        return fallback

    def _fetch_versions(self, package: str, app_name: str | None) -> list[dict]:
        cached = self._cache.get(package)
        if cached and time.time() - cached[0] < 600:
            return cached[1]
        slug = self._slug_for(package, app_name)
        pairs: list[dict] = []
        seen: set[str] = set()
        for page in range(1, 6):
            url = f"{APKPURE_BASE}/{slug}/{package}/versions"
            if page > 1:
                url += f"?page={page}"
            try:
                from .util import http_bytes

                _, _, data = http_bytes(
                    url,
                    headers={"User-Agent": CHROME_UA, "Accept-Language": "en-US,en;q=0.9"},
                    timeout=60,
                    max_bytes=8 * 1024 * 1024,
                )
            except Exception as exc:
                if page == 1:
                    raise ProviderError(f"APKPure versions page failed: {exc}") from exc
                break
            text = data.decode("utf-8", "replace")
            page_pairs = re.findall(
                r'data-dt-version="([^"]+)"\s+data-dt-version-code="(\d+)"', text
            )
            if not page_pairs:
                break
            for version, code in page_pairs:
                if version not in seen:
                    seen.add(version)
                    pairs.append({"version": version, "version_code": int(code)})
            if len(pairs) >= 80:
                break
            time.sleep(0.4)
        if not pairs:
            raise ProviderError(f"APKPure returned no versions for {package}")
        self._cache[package] = (time.time(), pairs)
        return pairs

    def find(
        self,
        package: str,
        versions: set[str] | None,
        arch_prefs: list[str],
        app_name: str | None = None,
        apk_file_type: str | None = None,
    ) -> list[Candidate]:
        pairs = self._fetch_versions(package, app_name)
        wanted = [pair for pair in pairs if versions is None or pair["version"] in versions]
        candidates = []
        for pair in wanted[:12]:
            version = pair["version"]
            # Skip APKPure -SECONDARY variants (non-canonical package builds),
            # but keep real release channels such as -release and -prod.
            if "SECONDARY" in version.upper():
                continue
            split = (apk_file_type or "").upper() == "APKM"
            endpoint = f"{APKPURE_DL}/b/{'XAPK' if split else 'APK'}/{package}"
            url = f"{endpoint}?versionCode={pair['version_code']}"
            candidates.append(
                Candidate(
                    provider=self.name,
                    package=package,
                    version=version,
                    version_code=pair["version_code"],
                    arch=None,
                    url=url,
                    filename=f"{package}-{version}.{'xapk' if split else 'apk'}",
                    kind="bundle" if split else "apk",
                    headers={
                        "User-Agent": CHROME_UA,
                        "Referer": f"{APKPURE_BASE}/",
                        "Accept": "*/*",
                    },
                )
            )
        return candidates


class ProviderManager:
    def __init__(self, cfg: Config, db: Database):
        self.cfg = cfg
        self.db = db
        self.archive = ArchiveOrgProvider()
        self.apkpure = ApkPureProvider()
        from .apkmirror import ApkMirrorProvider

        self.apkmirror = ApkMirrorProvider(cfg)

    def order(self, override: str | None = None) -> list[str]:
        value = (override or "").strip() or self.db.get_setting("providers", "archive_org,apkpure")
        result = []
        for part in value.split(","):
            name = part.strip()
            if name in {"archive_org", "apkpure", "apkmirror"} and name not in result:
                result.append(name)
        return result or ["archive_org", "apkpure"]

    def find(
        self,
        *,
        package: str,
        versions: list[str] | None,
        arch_prefs: list[str],
        apk_file_type: str | None,
        app_name: str | None,
        provider_order: str | None = None,
        log=None,
    ) -> list[Candidate]:
        allowed = set(versions) if versions else None
        candidates: list[Candidate] = []
        errors = []
        for name in self.order(provider_order):
            try:
                if name == "archive_org":
                    found = self.archive.find(package, allowed, arch_prefs)
                elif name == "apkpure":
                    found = self.apkpure.find(
                        package, allowed, arch_prefs, app_name=app_name, apk_file_type=apk_file_type
                    )
                elif name == "apkmirror":
                    found = self.apkmirror.find(
                        package, allowed, arch_prefs, app_name=app_name, apk_file_type=apk_file_type
                    )
                else:
                    continue
                candidates.extend(found)
                if log:
                    log(f"Provider {name}: {len(found)} candidate(s)")
            except Exception as exc:
                errors.append(f"{name}: {exc}")
                if log:
                    log(f"Provider {name} failed: {exc}")
        if apk_file_type == "APK_REQUIRED":
            candidates = [candidate for candidate in candidates if candidate.kind == "apk"]
        elif apk_file_type == "APKM":
            candidates.sort(key=lambda candidate: 0 if candidate.kind == "bundle" else 1)
        # Provider order is a tiebreaker; versions and arch are the primary keys.
        provider_rank = {name: index for index, name in enumerate(self.order(provider_order))}
        from .util import version_key

        def kind_rank(candidate):
            if apk_file_type == "APKM":
                return 0 if candidate.kind == "bundle" else 1
            return 0 if candidate.kind == "apk" else 1

        candidates.sort(
            key=lambda candidate: (
                version_key(candidate.version),
                -kind_rank(candidate),
                -_arch_rank(candidate.arch, arch_prefs),
                -provider_rank.get(candidate.provider, 99),
            ),
            reverse=True,
        )
        if not candidates and errors:
            raise ProviderError("; ".join(errors))
        return candidates

    def download(self, candidate: Candidate, dest: Path, log=None) -> Path:
        max_mb = self.db.get_int("max_download_mb", 500)
        max_bytes = max(1, max_mb) * 1024 * 1024
        if candidate.provider == "apkmirror":
            return self.apkmirror.download(candidate, dest, max_bytes=max_bytes, log=log)
        if log:
            log(f"Downloading {candidate.filename} from {candidate.provider} ({human_size(candidate.size or 0)})")
        headers = {"User-Agent": CHROME_UA, **candidate.headers}
        last_error = None
        for attempt in range(3):
            try:
                path, response_headers, size = download_file(
                    candidate.url,
                    dest,
                    headers=headers,
                    timeout=600,
                    max_bytes=max(1, max_mb) * 1024 * 1024,
                    allow_private=self.db.get_bool("allow_private_urls", False),
                    progress=(
                        (lambda current, total: log(f"Downloaded {human_size(current)}" + (f" / {human_size(total)}" if total else "")))
                        if log
                        else None
                    ),
                )
                break
            except Exception as exc:
                last_error = exc
                if attempt == 2:
                    raise
                if log:
                    log(f"Download attempt {attempt + 1} failed: {exc}; retrying")
                time.sleep(2 * (attempt + 1))
        else:
            raise last_error  # type: ignore[misc]
        if log:
            log(f"Downloaded {human_size(size)} to {path.name}")
        return path
