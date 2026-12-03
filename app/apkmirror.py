"""APKMirror provider using a FlareSolverr sidecar.

APKMirror serves Cloudflare challenges to datacenter clients.  The provider
asks FlareSolverr to solve the release/download pages, then uses curl_cffi
(Chrome TLS impersonation) with the returned clearance cookies to fetch the
signed download URL.  It is opt-in per profile via ``provider_order``.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import Config
from .providers import Candidate, ProviderError

try:  # optional import: deployments without the provider still start
    from curl_cffi import requests as curl_requests
except Exception:  # pragma: no cover - exercised only when dependency is absent
    curl_requests = None

BASE = "https://www.apkmirror.com"
# package -> (developer slug, app slug, version-page prefix)
APPS = {
    "com.twitter.android": ("x-corp", "twitter", "x"),
}
CHROME_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
)


def _version_slug(version: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", version.lower()).strip("-")


class ApkMirrorProvider:
    name = "apkmirror"

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def _fs_get(self, url: str, timeout: int = 180) -> dict:
        endpoint = (self.cfg.flaresolverr_url or "").strip().rstrip("/")
        if not endpoint:
            raise ProviderError("APKMirror requires PATCHDECK_FLARESOLVERR_URL")
        if not endpoint.endswith("/v1"):
            endpoint += "/v1"
        payload = json.dumps(
            {"cmd": "request.get", "url": url, "maxTimeout": timeout * 1000}
        ).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout + 30) as response:
                data = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise ProviderError(f"FlareSolverr request failed: {exc}") from exc
        if data.get("status") != "ok":
            raise ProviderError(
                f"FlareSolverr could not solve {url}: {data.get('message') or data.get('status')}"
            )
        solution = data.get("solution") or {}
        if not solution.get("response"):
            raise ProviderError(f"FlareSolverr returned no HTML for {url}")
        return solution

    @staticmethod
    def _absolute(href: str) -> str:
        if href.startswith("http://") or href.startswith("https://"):
            return href
        return BASE + "/" + href.lstrip("/")

    def _release_page(self, package: str, version: str) -> str | None:
        mapping = APPS.get(package)
        if not mapping:
            return None
        developer, app, prefix = mapping
        page = f"{prefix}-{_version_slug(version)}-release"
        return f"{BASE}/apk/{developer}/{app}/{page}/"

    def find(
        self,
        package: str,
        versions: set[str] | None,
        arch_prefs: list[str],
        app_name: str | None = None,
        apk_file_type: str | None = None,
    ) -> list[Candidate]:
        if not versions:
            return []
        mapping = APPS.get(package)
        if not mapping:
            return []
        results: list[Candidate] = []
        for version in sorted(versions, reverse=True)[:3]:
            try:
                candidate = self._resolve(package, version)
            except Exception as exc:
                raise ProviderError(f"APKMirror {package} {version}: {exc}") from exc
            if candidate:
                results.append(candidate)
        return results

    def _resolve(self, package: str, version: str) -> Candidate | None:
        release_url = self._release_page(package, version)
        if not release_url:
            return None
        release = self._fs_get(release_url)["response"]
        links = re.findall(r'href="([^"]*android-apk-download/)"', release)
        if not links:
            # APKMirror sometimes uses the versioned universal URL directly.
            mapping = APPS[package]
            developer, app, prefix = mapping
            slug = f"{prefix}-{_version_slug(version)}"
            links = [f"{BASE}/apk/{developer}/{app}/{slug}-android-apk-download/"]
        download_page = self._absolute(links[0])

        page = self._fs_get(download_page)["response"]
        key_match = re.search(r'download/\?key=([a-f0-9]+)', page)
        if not key_match:
            raise ProviderError("download key not found on APKMirror page")
        redirect_url = download_page.rstrip("/") + "/download/?key=" + key_match.group(1)
        redirect = self._fs_get(redirect_url)
        body = redirect["response"]
        file_match = re.search(r'download\.php\?id=(\d+)&(?:amp;)?key=([a-f0-9]+)', body)
        if not file_match:
            raise ProviderError("direct download link not found on APKMirror page")
        file_url = (
            f"{BASE}/wp-content/themes/APKMirror/download.php"
            f"?id={file_match.group(1)}&key={file_match.group(2)}"
        )
        cookies = "; ".join(
            f"{cookie['name']}={cookie['value']}"
            for cookie in redirect.get("cookies") or []
            if cookie.get("name") and cookie.get("value")
        )
        headers = {
            "User-Agent": redirect.get("userAgent") or CHROME_UA,
            "Referer": redirect_url,
            "Accept": "*/*",
        }
        if cookies:
            headers["Cookie"] = cookies
        return Candidate(
            provider=self.name,
            package=package,
            version=version,
            version_code=None,
            arch=None,
            url=file_url,
            filename=f"{package}-{version}.apkm",
            kind="bundle",
            headers=headers,
        )

    def download(self, candidate: Candidate, dest: Path, *, max_bytes: int, log=None) -> Path:
        if curl_requests is None:
            raise ProviderError("curl_cffi is required for the APKMirror provider")
        headers = dict(candidate.headers)
        if log:
            log(f"APKMirror: downloading {candidate.filename}")
        try:
            response = curl_requests.get(
                candidate.url,
                headers=headers,
                impersonate="chrome",
                timeout=180,
                stream=True,
                allow_redirects=True,
            )
            if response.status_code != 200:
                raise ProviderError(f"APKMirror download returned HTTP {response.status_code}")
            total = int(response.headers.get("content-length") or 0)
            if total and total > max_bytes:
                raise ProviderError(f"APKMirror file is larger than the download limit: {total} bytes")
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".part")
            written = 0
            last = time.time()
            with open(tmp, "wb") as fh:
                for chunk in response.iter_content(chunk_size=1024 * 256):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > max_bytes:
                        raise ProviderError("APKMirror download exceeded the configured limit")
                    fh.write(chunk)
                    if log and time.time() - last > 5:
                        last = time.time()
                        log(f"APKMirror: downloaded {written // (1024 * 1024)} MB")
            os.replace(tmp, dest)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"APKMirror download failed: {exc}") from exc
        if log:
            log(f"APKMirror: downloaded {written} bytes to {dest.name}")
        return dest
