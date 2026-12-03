"""Morphe Desktop CLI adapter."""
from __future__ import annotations

import json
import re
import tempfile
import zipfile
from pathlib import Path

from .config import Config
from .metadata import parse_patch_list_text
from .util import RunResult, read_json, run_logged


class CliError(RuntimeError):
    pass


def read_mpp_manifest(path: str | Path) -> dict:
    """Read the bundle manifest (META-INF/MANIFEST.MF) without extracting the JAR."""
    with zipfile.ZipFile(path) as zf:
        try:
            raw = zf.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
        except KeyError:
            return {}
    # Manifest continuation lines start with a single space.
    unfolded = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\n ", "")
    result = {}
    for line in unfolded.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            result[key.strip()] = value.strip()
    return result


class MorpheCli:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._version: str | None = None

    @property
    def jar(self) -> Path:
        return Path(self.cfg.cli_jar)

    def base(self) -> list[str]:
        if not self.jar.exists():
            raise CliError(f"Morphe CLI jar not found at {self.jar}")
        return [self.cfg.java, *self.cfg.java_opts, "-jar", str(self.jar)]

    def version(self, refresh: bool = False) -> str:
        if self._version and not refresh:
            return self._version
        if not self.jar.exists():
            raise CliError(f"Morphe CLI jar not found at {self.jar}")
        proc = __import__("subprocess").run(
            [self.cfg.java, "-jar", str(self.jar), "--version"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        match = re.search(r"Morphe Desktop\s+v([^\s]+)", output)
        if not match:
            raise CliError(f"Could not determine Morphe CLI version: {output.strip()[:300]}")
        self._version = match.group(1)
        return self._version

    def _run_capture(self, args: list[str], *, timeout: int = 180) -> str:
        with tempfile.NamedTemporaryFile(prefix="cli-", suffix=".log", delete=False) as fh:
            log_path = fh.name
        try:
            result = run_logged(self.base() + args, log_path=log_path, timeout=timeout)
            try:
                output = Path(log_path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                output = result.output_tail
            if result.returncode != 0 or result.timed_out:
                raise CliError(
                    f"Morphe CLI command failed ({'timeout' if result.timed_out else result.returncode}): "
                    f"{output.strip()[-1200:]}"
                )
            return output
        finally:
            try:
                Path(log_path).unlink()
            except OSError:
                pass

    def list_patches(self, bundle_path: str | Path) -> list[dict]:
        output = self._run_capture(
            ["list-patches", "--patches", str(bundle_path), "-p", "-v", "-o", "-x"],
            timeout=300,
        )
        return parse_patch_list_text(output)

    def options_create(self, bundle_path: str | Path, package: str) -> dict[str, dict]:
        fd, out_name = tempfile.mkstemp(prefix="options-", suffix=".json")
        __import__("os").close(fd)
        try:
            self._run_capture(
                [
                    "options-create",
                    "-p",
                    str(bundle_path),
                    "-o",
                    out_name,
                    "-f",
                    package,
                ],
                timeout=300,
            )
            data = read_json(out_name, None)
            if not isinstance(data, list) or not data:
                return {}
            patches = data[0].get("patches") if isinstance(data[0], dict) else {}
            return patches if isinstance(patches, dict) else {}
        finally:
            try:
                Path(out_name).unlink()
            except OSError:
                pass

    def patch(
        self,
        *,
        sources: list[dict],
        selected: list[dict],
        disabled: list[dict],
        input_apk: str | Path,
        output_apk: str | Path,
        result_path: str | Path,
        options_path: str | Path,
        temp_path: str | Path,
        archs: list[str],
        keystore_path: str | Path,
        keystore_password: str,
        keystore_alias: str,
        log_path: str | Path,
        timeout: int,
        on_line=None,
    ) -> tuple[RunResult, dict | None]:
        cmd = self.base() + ["patch"]
        for source in sources:
            source_id = source["id"]
            cmd += ["-p", str(source["bundle_path"])]
            for entry in selected:
                if entry.get("source_id") != source_id:
                    continue
                index = entry["patch"].get("index", -1)
                if index is None or index < 0:
                    raise CliError(
                        f"Patch '{entry['patch']['name']}' has no CLI index; the bundle metadata is incomplete"
                    )
                cmd += ["--ei", str(index)]
            for entry in disabled:
                if entry.get("source_id") != source_id:
                    continue
                patch = entry.get("patch") or entry
                index = patch.get("index", -1)
                if index is not None and index >= 0:
                    cmd += ["--di", str(index)]
        cmd += [
            "--exclusive",
            "--options-file",
            str(options_path),
            "--keystore",
            str(keystore_path),
            "--keystore-password",
            keystore_password,
            "--keystore-entry-alias",
            keystore_alias,
            "--keystore-entry-password",
            keystore_password,
            "--temporary-files-path",
            str(temp_path),
            "-r",
            str(result_path),
            "-o",
            str(output_apk),
        ]
        if archs:
            cmd += ["--striplibs", ",".join(archs)]
        cmd.append(str(input_apk))
        result = run_logged(cmd, log_path=log_path, timeout=timeout, on_line=on_line)
        parsed = read_json(result_path, None)
        if not isinstance(parsed, dict):
            parsed = None
        return result, parsed
