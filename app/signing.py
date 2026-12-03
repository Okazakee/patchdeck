"""Persistent signing identity management."""
from __future__ import annotations

import os
import re
import secrets
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .util import atomic_write


class SigningError(RuntimeError):
    pass


@dataclass
class KeystoreInfo:
    path: Path
    alias: str
    password: str
    sha256: str
    created: bool = False


_SHA256_RE = re.compile(r"SHA256:\s*([0-9A-Fa-f:]+)")


def _keytool_list(cfg: Config, path: Path, password: str, alias: str) -> str:
    proc = subprocess.run(
        [
            "keytool",
            "-list",
            "-v",
            "-keystore",
            str(path),
            "-storepass",
            password,
            "-alias",
            alias,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise SigningError(f"Could not read keystore: {(proc.stderr or proc.stdout).strip()[:400]}")
    return (proc.stdout or "") + (proc.stderr or "")


def ensure_keystore(cfg: Config, alias: str = "patchdeck") -> KeystoreInfo:
    path = Path(cfg.keystore_path or (cfg.data_dir / "keystore.jks"))
    pass_path = Path(cfg.keystore_pass_path or (cfg.data_dir / "keystore.pass"))
    created = False
    if path.exists():
        if not pass_path.exists():
            raise SigningError(
                f"Keystore exists at {path} but {pass_path} is missing. Restore the password file or the signing key."
            )
        password = pass_path.read_text(encoding="utf-8").strip()
        output = _keytool_list(cfg, path, password, alias)
    else:
        if pass_path.exists():
            raise SigningError(
                f"{pass_path} exists but the keystore is missing. Restore {path} from backup instead of generating a new identity."
            )
        password = secrets.token_urlsafe(24)
        path.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [
                "keytool",
                "-genkeypair",
                "-keystore",
                str(path),
                "-alias",
                alias,
                "-keyalg",
                "RSA",
                "-keysize",
                "2048",
                "-validity",
                "10000",
                "-storepass",
                password,
                "-keypass",
                password,
                "-dname",
                "CN=PatchDeck, OU=Self-hosted APK patching, O=PatchDeck",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            raise SigningError(f"keytool failed: {(proc.stderr or proc.stdout).strip()[:500]}")
        os.chmod(path, 0o600)
        atomic_write(pass_path, password + "\n", 0o600)
        created = True
        output = _keytool_list(cfg, path, password, alias)

    match = _SHA256_RE.search(output)
    if not match:
        raise SigningError("Could not read the certificate SHA-256 fingerprint from keytool")
    sha256 = match.group(1).replace(":", "").lower()
    return KeystoreInfo(path=path, alias=alias, password=password, sha256=sha256, created=created)
