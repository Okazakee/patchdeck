"""PatchDeck configuration and filesystem layout."""
from __future__ import annotations

import os
import secrets
import shlex
from dataclasses import dataclass, field
from pathlib import Path

APP_NAME = "PatchDeck"
VERSION = "0.1.0"


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Config:
    data_dir: Path
    bind: str = "0.0.0.0"
    port: int = 8080
    timezone: str = "Europe/Rome"
    java: str = "java"
    java_opts: list[str] = field(default_factory=lambda: ["-Xmx4g"])
    cli_jar: Path = Path("/opt/morphe/morphe-desktop.jar")
    apksigner_jar: Path = Path("/opt/morphe/apksigner.jar")
    apkeditor_jar: Path = Path("/opt/morphe/APKEditor.jar")
    flaresolverr_url: str = ""
    token: str = ""
    token_path: Path | None = None
    db_path: Path | None = None
    artifacts_dir: Path | None = None
    logs_dir: Path | None = None
    tmp_dir: Path | None = None
    bundles_dir: Path | None = None
    uploads_dir: Path | None = None
    morphe_dir: Path | None = None
    keystore_path: Path | None = None
    keystore_pass_path: Path | None = None
    max_upload_mb: int = 500
    max_json_body: int = 2 * 1024 * 1024
    source_refresh_hours: int = 12

    @classmethod
    def from_env(cls, data_dir: str | Path | None = None) -> "Config":
        root = Path(data_dir or os.environ.get("PATCHDECK_DATA_DIR", "/data")).resolve()
        java_opts = shlex.split(os.environ.get("PATCHDECK_JAVA_OPTS", "-Xmx4g"))
        cfg = cls(
            data_dir=root,
            bind=os.environ.get("PATCHDECK_BIND", "0.0.0.0"),
            port=int(os.environ.get("PATCHDECK_PORT", "8080")),
            timezone=os.environ.get("PATCHDECK_TZ", "Europe/Rome"),
            java=os.environ.get("PATCHDECK_JAVA", "java"),
            java_opts=java_opts,
            cli_jar=Path(os.environ.get("PATCHDECK_CLI_JAR", "/opt/morphe/morphe-desktop.jar")),
            apksigner_jar=Path(os.environ.get("PATCHDECK_APKSIGNER_JAR", "/opt/morphe/apksigner.jar")),
            apkeditor_jar=Path(os.environ.get("PATCHDECK_APKEDITOR_JAR", "/opt/morphe/APKEditor.jar")),
            flaresolverr_url=os.environ.get("PATCHDECK_FLARESOLVERR_URL", "").strip(),
            max_upload_mb=int(os.environ.get("PATCHDECK_MAX_UPLOAD_MB", "500")),
            source_refresh_hours=int(os.environ.get("PATCHDECK_SOURCE_REFRESH_HOURS", "12")),
        )
        cfg.ensure_layout()
        return cfg

    def ensure_layout(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir = self.data_dir / "artifacts"
        self.logs_dir = self.data_dir / "logs"
        self.tmp_dir = self.data_dir / "tmp"
        self.bundles_dir = self.data_dir / "bundles"
        self.uploads_dir = self.data_dir / "uploads"
        self.morphe_dir = self.data_dir / "morphe"
        self.db_path = self.data_dir / "patchdeck.db"
        self.keystore_path = self.data_dir / "keystore.jks"
        self.keystore_pass_path = self.data_dir / "keystore.pass"
        self.token_path = self.data_dir / "api_token"
        for path in (
            self.artifacts_dir,
            self.logs_dir,
            self.tmp_dir,
            self.bundles_dir,
            self.uploads_dir,
            self.morphe_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("MORPHE_DATA_DIR", str(self.morphe_dir))
        self._load_or_create_token()
        try:
            os.chmod(self.data_dir, 0o750)
        except OSError:
            pass

    def _load_or_create_token(self) -> None:
        env_token = os.environ.get("PATCHDECK_TOKEN", "").strip()
        if env_token:
            self.token = env_token
            return
        assert self.token_path is not None
        try:
            token = self.token_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            token = ""
        if not token:
            token = secrets.token_urlsafe(32)
            tmp = self.token_path.with_suffix(".tmp")
            tmp.write_text(token + "\n", encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.token_path)
        self.token = token

    def rotate_token(self) -> str:
        assert self.token_path is not None
        token = secrets.token_urlsafe(32)
        tmp = self.token_path.with_suffix(".tmp")
        tmp.write_text(token + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.token_path)
        self.token = token
        return token
