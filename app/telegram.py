"""Telegram Bot API delivery with optional self-hosted Bot API server."""
from __future__ import annotations

import html
import http.client
import json
import mimetypes
import os
import secrets
import ssl
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .db import Database
from .util import human_size, iso, redact, utc_now, validate_url

CLOUD_API = "https://api.telegram.org"
CLOUD_DOCUMENT_LIMIT = 50_000_000


class DeliveryError(RuntimeError):
    pass


@dataclass
class Destination:
    chat_id: str
    message_thread_id: str | None = None
    label: str | None = None

    def to_dict(self) -> dict:
        value = {"chat_id": self.chat_id}
        if self.message_thread_id:
            value["message_thread_id"] = self.message_thread_id
        if self.label:
            value["label"] = self.label
        return value


class TelegramClient:
    def __init__(self, cfg: Config, db: Database):
        self.cfg = cfg
        self.db = db

    def settings(self) -> dict:
        return {
            "enabled": self.db.get_bool("telegram_enabled", False),
            "token": self.db.get_setting("telegram_token", "").strip()
            or os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            "chat_id": self.db.get_setting("telegram_chat_id", "").strip(),
            "api_base": (self.db.get_setting("telegram_api_base", CLOUD_API).strip() or CLOUD_API).rstrip("/"),
            "topic_id": self.db.get_setting("telegram_topic_id", "").strip(),
        }

    def configured(self) -> bool:
        settings = self.settings()
        return bool(settings["token"] and settings["chat_id"])

    def destinations(self, profile: dict | None = None) -> list[Destination]:
        settings = self.settings()
        if not settings["enabled"]:
            return []
        raw = []
        if profile:
            raw = self.db.loads(profile.get("telegram_json"), []) or []
        if raw:
            result = []
            for item in raw:
                if isinstance(item, str):
                    item = {"chat_id": item}
                if not isinstance(item, dict):
                    continue
                chat_id = str(item.get("chat_id") or "").strip()
                if not chat_id:
                    continue
                result.append(
                    Destination(
                        chat_id=chat_id,
                        message_thread_id=str(item["message_thread_id"]).strip()
                        if item.get("message_thread_id")
                        else None,
                        label=item.get("label"),
                    )
                )
            return result
        if settings["chat_id"]:
            return [
                Destination(
                    chat_id=settings["chat_id"],
                    message_thread_id=settings["topic_id"] or None,
                )
            ]
        return []

    def _request(self, method: str, payload: dict) -> dict:
        settings = self.settings()
        token = settings["token"]
        if not token:
            raise DeliveryError("Telegram bot token is not configured")
        base = settings["api_base"]
        parsed = urllib.parse.urlparse(base)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise DeliveryError("Invalid Telegram API base URL")
        url = f"{base}/bot{token}/{method}"
        # API bases are admin-controlled; local Bot API servers are expected to
        # be private, so do not apply the SSRF private-address rule here.
        body = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "PatchDeck/0.1"},
        )
        context = ssl.create_default_context() if parsed.scheme == "https" else None
        last_error: Exception | None = None
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=60, context=context) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read(2048).decode("utf-8", "replace")
                except Exception:
                    pass
                last_error = DeliveryError(redact(body or f"HTTP {exc.code}"))
                if exc.code not in {429, 500, 502, 503, 504} or attempt == 3:
                    raise last_error from exc
                time.sleep(min(30, 2 ** attempt))
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
                last_error = DeliveryError(redact(str(exc)))
                if attempt == 3:
                    raise last_error from exc
                time.sleep(1.5 * (attempt + 1))
        else:
            raise last_error or DeliveryError("Telegram request failed")
        if not data.get("ok"):
            raise DeliveryError(redact(data.get("description") or "Telegram API error"))
        return data.get("result") or {}

    def test(self, chat_id: str | None = None, topic_id: str | None = None) -> dict:
        settings = self.settings()
        chat_id = (chat_id or settings["chat_id"]).strip()
        if not chat_id:
            raise DeliveryError("No Telegram chat ID configured")
        payload = {"chat_id": chat_id, "text": "PatchDeck test message: Telegram delivery is configured correctly."}
        if topic_id:
            payload["message_thread_id"] = topic_id
        result = self._request("sendMessage", payload)
        return {"message_id": result.get("message_id"), "chat": result.get("chat", {}).get("id")}

    def send_document(self, artifact: dict, destination: Destination, caption: str) -> dict:
        settings = self.settings()
        token = settings["token"]
        if not token:
            raise DeliveryError("Telegram bot token is not configured")
        base = settings["api_base"]
        parsed = urllib.parse.urlparse(base)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise DeliveryError("Invalid Telegram API base URL")
        path = Path(artifact["path"])
        if not path.exists():
            raise DeliveryError("Artifact file is missing on disk")
        size = path.stat().st_size
        if parsed.hostname == "api.telegram.org" and size > CLOUD_DOCUMENT_LIMIT:
            raise DeliveryError(
                f"APK is {human_size(size)}; the Telegram cloud Bot API allows {human_size(CLOUD_DOCUMENT_LIMIT)}. "
                "Configure a self-hosted Bot API server and set TELEGRAM_API_BASE, or deliver this artifact manually."
            )

        boundary = "----PatchDeck" + secrets.token_hex(12)
        fields = {
            "chat_id": destination.chat_id,
            "caption": caption[:1024],
            "parse_mode": "HTML",
        }
        if destination.message_thread_id:
            fields["message_thread_id"] = destination.message_thread_id

        def field_bytes(name: str, value: str) -> bytes:
            return (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")

        prefix = b"".join(field_bytes(name, value) for name, value in fields.items())
        mime = mimetypes.guess_type(path.name)[0] or "application/vnd.android.package-archive"
        safe_name = path.name.replace('"', "_")
        prefix += (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="document"; filename="{safe_name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8")
        suffix = f"\r\n--{boundary}--\r\n".encode("utf-8")
        total = len(prefix) + size + len(suffix)

        api_path = parsed.path.rstrip("/")
        target = f"{api_path}/bot{token}/sendDocument"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(parsed.hostname, port, timeout=300, context=ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(parsed.hostname, port, timeout=300)
        try:
            conn.putrequest("POST", target)
            conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
            conn.putheader("Content-Length", str(total))
            conn.putheader("User-Agent", "PatchDeck/0.1")
            conn.endheaders()
            conn.send(prefix)
            with open(path, "rb") as fh:
                while True:
                    block = fh.read(1024 * 256)
                    if not block:
                        break
                    conn.send(block)
            conn.send(suffix)
            resp = conn.getresponse()
            raw = resp.read()
        except Exception as exc:
            raise DeliveryError(redact(str(exc))) from exc
        finally:
            conn.close()
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise DeliveryError(f"Invalid Telegram response (HTTP {resp.status})") from exc
        if not data.get("ok"):
            raise DeliveryError(redact(data.get("description") or f"Telegram HTTP {resp.status}"))
        result = data.get("result") or {}
        return {"message_id": result.get("message_id"), "chat": result.get("chat", {}).get("id")}

    @staticmethod
    def caption(profile: dict, artifact: dict, source_label: str, previous_version: str | None = None) -> str:
        app = html.escape(profile.get("name") or artifact.get("package") or "App")
        lines = [
            f"<b>{app}</b> patched successfully",
            f"Version: <code>{html.escape(str(artifact.get('app_version') or '?'))}</code>",
            f"Patch source: {html.escape(source_label or '?')}",
            f"Architecture: <code>{html.escape(str(artifact.get('arch') or '?'))}</code>",
            f"Built: {html.escape(str(artifact.get('created_at') or iso()))}",
            f"Size: {human_size(int(artifact.get('size') or 0))}",
            f"SHA-256: <code>{html.escape(str(artifact.get('sha256') or ''))}</code>",
        ]
        if previous_version and previous_version != artifact.get("app_version"):
            lines.insert(3, f"Updated from: <code>{html.escape(previous_version)}</code>")
        text = "\n".join(lines)
        return text[:1024]
