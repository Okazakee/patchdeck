"""Small, dependency-free helpers used across PatchDeck."""
from __future__ import annotations

import hashlib
import html
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

USER_AGENT = "PatchDeck/0.1 (+https://github.com/; self-hosted APK patcher)"
CHUNK = 1024 * 256


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    dt = dt or utc_now()
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def sha256_file(path: str | Path, chunk: int = CHUNK) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def atomic_write(path: str | Path, data: bytes | str, mode: int = 0o600) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            if isinstance(data, str):
                data = data.encode("utf-8")
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def atomic_json(path: str | Path, value, mode: int = 0o600) -> None:
    atomic_write(path, json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False), mode)


def read_json(path: str | Path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def bool_int(value) -> int:
    return 1 if value else 0


def clamp_int(value, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def safe_filename(name: str, fallback: str = "file") -> str:
    name = (name or "").strip().replace("\\", "/").split("/")[-1]
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
    name = name.strip("._")
    if not name:
        name = fallback
    return name[:180]


def safe_package(package: str) -> str:
    package = (package or "").strip()
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+", package):
        raise ValueError(f"Invalid Android package name: {package!r}")
    return package


def human_size(num: int | float) -> str:
    num = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.1f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024
    return f"{num:.1f} GB"


version_token_re = re.compile(r"\d+|[A-Za-z]+")


def version_key(value: str) -> tuple:
    """Deterministic, locale-free ordering for Android version names."""
    tokens = version_token_re.findall(str(value or ""))
    return tuple((0, int(tok)) if tok.isdigit() else (1, tok.lower()) for tok in tokens)


def version_gt(a: str, b: str) -> bool:
    return version_key(a) > version_key(b)


def sort_versions(versions: Iterable[str], reverse: bool = True) -> list[str]:
    return sorted(set(versions), key=version_key, reverse=reverse)


def redact(text: str) -> str:
    if not text:
        return text
    text = re.sub(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b", "<telegram-token>", text)
    text = re.sub(r"(?i)(authorization:\s*bearer)\s+\S+", r"\1 <redacted>", text)
    text = re.sub(r"(?i)\b(password|passwd|token|secret|api[_-]?key)\s*[=:]\s*\S+", r"\1=<redacted>", text)
    return text


def tail_text(path: str | Path, lines: int = 200) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            block = min(size, max(8192, lines * 400))
            fh.seek(size - block)
            data = fh.read().decode("utf-8", "replace")
        return "\n".join(data.splitlines()[-lines:])
    except FileNotFoundError:
        return ""


def ensure_under(path: str | Path, root: str | Path) -> Path:
    path = Path(path).resolve()
    root = Path(root).resolve()
    if path != root and root not in path.parents:
        raise ValueError("Path escapes the data directory")
    return path


def is_private_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _resolve_host(host: str, port: int) -> list:
    """Retry a few times: Docker's embedded DNS can be briefly unavailable at boot."""
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            return socket.getaddrinfo(host, port)
        except socket.gaierror as exc:
            last_error = exc
            time.sleep(0.4 * (attempt + 1))
    raise last_error  # type: ignore[misc]


def validate_url(url: str, allow_private: bool = False) -> str:
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("Only http:// and https:// URLs are allowed")
    if not parsed.hostname:
        raise ValueError("URL has no host")
    if parsed.username or parsed.password:
        raise ValueError("URLs with embedded credentials are not allowed")
    if parsed.hostname in {"localhost", "localhost.localdomain"} and not allow_private:
        raise ValueError("Localhost URLs are not allowed")
    try:
        infos = _resolve_host(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve {parsed.hostname}: {exc}") from exc
    for info in infos:
        ip = info[4][0]
        if is_private_ip(ip) and not allow_private:
            raise ValueError(f"URL resolves to a private address ({ip}); enable private URLs deliberately")
    return urllib.parse.urlunparse(parsed)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_private: bool):
        self.allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_url(newurl, self.allow_private)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(allow_private: bool) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_SafeRedirectHandler(allow_private))


def http_bytes(
    url: str,
    *,
    headers: dict | None = None,
    timeout: int = 30,
    max_bytes: int = 8 * 1024 * 1024,
    allow_private: bool = False,
) -> tuple[int, dict, bytes]:
    validate_url(url, allow_private)
    request_headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        request_headers.update(headers)
    req = urllib.request.Request(url, headers=request_headers)
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            with _opener(allow_private).open(req, timeout=timeout) as resp:
                length = resp.headers.get("Content-Length")
                if length and int(length) > max_bytes:
                    raise ValueError(f"Response too large ({length} bytes)")
                data = resp.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ValueError("Response exceeded the size limit")
                return resp.status, dict(resp.headers), data
        except urllib.error.HTTPError as exc:
            body = exc.read(2048).decode("utf-8", "replace")
            raise ValueError(f"HTTP {exc.code} from {urllib.parse.urlparse(url).netloc}: {body[:300]}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last_error = exc
            if isinstance(exc, ValueError) and "Could not resolve" not in str(exc):
                raise
            if attempt == 2:
                break
            time.sleep(1.5 * (attempt + 1))
    raise ValueError(f"Request failed after retries: {last_error}")


def http_json(url: str, **kwargs) -> dict:
    _, _, data = http_bytes(url, **kwargs)
    return json.loads(data.decode("utf-8"))


def content_disposition_filename(headers: dict) -> str | None:
    value = ""
    for key, val in headers.items():
        if key.lower() == "content-disposition":
            value = val
            break
    if not value:
        return None
    match = re.search(r"filename\*=UTF-8''([^;]+)", value, re.I)
    if match:
        return urllib.parse.unquote(match.group(1))
    match = re.search(r'filename="?([^";]+)"?', value, re.I)
    if match:
        return match.group(1)
    return None


def download_file(
    url: str,
    dest: str | Path,
    *,
    headers: dict | None = None,
    timeout: int = 120,
    max_bytes: int = 1024 * 1024 * 1024,
    allow_private: bool = False,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[Path, dict, int]:
    """Download to a temp file, then atomically move it into place."""
    validate_url(url, allow_private)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    request_headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        request_headers.update(headers)
    req = urllib.request.Request(url, headers=request_headers)
    fd, tmp_name = tempfile.mkstemp(prefix=".part-", dir=str(dest.parent))
    total = 0
    try:
        with os.fdopen(fd, "wb") as out:
            with _opener(allow_private).open(req, timeout=timeout) as resp:
                length_header = resp.headers.get("Content-Length")
                expected = int(length_header) if length_header and length_header.isdigit() else 0
                if expected and expected > max_bytes:
                    raise ValueError(f"File is too large ({human_size(expected)}, limit {human_size(max_bytes)})")
                while True:
                    block = resp.read(CHUNK)
                    if not block:
                        break
                    total += len(block)
                    if total > max_bytes:
                        raise ValueError(f"Download exceeded the size limit ({human_size(max_bytes)})")
                    out.write(block)
                    if progress:
                        progress(total, expected)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, dest)
        # Re-open headers after the response closed.
        return dest, dict(resp.headers), total
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


@dataclass
class RunResult:
    returncode: int
    elapsed_seconds: float
    peak_rss_mb: float
    timed_out: bool
    output_tail: str


def run_logged(
    cmd: list[str],
    *,
    log_path: str | Path,
    timeout: int = 3600,
    env: dict | None = None,
    cwd: str | Path | None = None,
    on_line: Callable[[str], None] | None = None,
) -> RunResult:
    """Run a subprocess, stream stdout+stderr to a log, and measure peak RSS.

    The command line is never written to the log, so keystore passwords passed as
    arguments do not end up on disk in the log file.
    """
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.time()
    peak_kb = 0
    timed_out = False
    tail: list[str] = []
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        cwd=str(cwd) if cwd else None,
        env={**os.environ, **(env or {})},
        start_new_session=True,
    )

    def monitor() -> None:
        nonlocal peak_kb
        while proc.poll() is None:
            try:
                with open(f"/proc/{proc.pid}/status", "r", encoding="ascii", errors="ignore") as fh:
                    for line in fh:
                        if line.startswith("VmRSS:"):
                            peak_kb = max(peak_kb, int(line.split()[1]))
                            break
            except OSError:
                pass
            time.sleep(0.15)

    def reader() -> None:
        assert proc.stdout is not None
        with open(log_path, "a", encoding="utf-8") as log:
            for line in proc.stdout:
                log.write(line)
                log.flush()
                clean = line.rstrip("\n")
                tail.append(clean)
                if len(tail) > 400:
                    del tail[:200]
                if on_line:
                    try:
                        on_line(clean)
                    except Exception:
                        pass

    monitor_thread = threading.Thread(target=monitor, daemon=True)
    reader_thread = threading.Thread(target=reader, daemon=True)
    monitor_thread.start()
    reader_thread.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.wait(timeout=30)
    reader_thread.join(timeout=10)
    monitor_thread.join(timeout=2)
    return RunResult(
        returncode=proc.returncode if proc.returncode is not None else -9,
        elapsed_seconds=round(time.time() - started, 2),
        peak_rss_mb=round(peak_kb / 1024, 1),
        timed_out=timed_out,
        output_tail="\n".join(tail[-60:]),
    )


def escape(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def remove_tree(path: str | Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
