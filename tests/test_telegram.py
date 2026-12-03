import http.server
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Config
from app.db import Database
from app.telegram import DeliveryError, Destination, TelegramClient


class _CaptureHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.server.captured = {
            "path": self.path,
            "body": self.rfile.read(length),
            "headers": dict(self.headers),
        }
        payload = json.dumps({"ok": True, "result": {"message_id": 9, "chat": {"id": 42}}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class TelegramTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config.from_env(Path(self.tmp.name) / "data")
        self.db = Database(self.cfg.db_path)
        self.db.init()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CaptureHandler)
        self.server.captured = None
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        self.db.set_setting("telegram_enabled", "1")
        self.db.set_setting("telegram_token", "123456:TESTTOKEN")
        self.db.set_setting("telegram_chat_id", "42")
        self.db.set_setting("telegram_api_base", f"http://127.0.0.1:{self.port}")
        self.client = TelegramClient(self.cfg, self.db)
        self.artifact_path = Path(self.tmp.name) / "test.apk"
        self.artifact_path.write_bytes(b"hello apk")
        self.artifact = {
            "id": 1,
            "path": str(self.artifact_path),
            "filename": "test.apk",
            "size": 9,
            "sha256": "a" * 64,
            "app_version": "1.2.3",
            "arch": "arm64-v8a",
            "bundle_version": "Test Patches v1.0",
            "created_at": "2026-12-03T12:00:00Z",
            "package": "com.example.app",
        }

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_destinations_global_and_profile_override(self):
        self.assertEqual([d.chat_id for d in self.client.destinations()], ["42"])
        profile = {"telegram_json": json.dumps([{"chat_id": "-100123", "message_thread_id": 7}])}
        destinations = self.client.destinations(profile)
        self.assertEqual(destinations[0].chat_id, "-100123")
        self.assertEqual(destinations[0].message_thread_id, "7")

    def test_send_document_multipart(self):
        caption = self.client.caption(
            {"name": "Example"}, self.artifact, "Test Patches v1.0", previous_version="1.2.2"
        )
        result = self.client.send_document(self.artifact, Destination("42"), caption)
        self.assertEqual(result["message_id"], 9)
        captured = self.server.captured
        self.assertIn(f"/bot123456:TESTTOKEN/sendDocument", captured["path"])
        body = captured["body"]
        self.assertIn(b'name="chat_id"', body)
        self.assertIn(b"42", body)
        self.assertIn(b'name="document"; filename="test.apk"', body)
        self.assertIn(b"hello apk", body)
        self.assertIn(b"Updated from", body)
        self.assertIn(b"1.2.2", body)

    def test_cloud_limit(self):
        self.db.set_setting("telegram_api_base", "https://api.telegram.org")
        with patch("app.telegram.CLOUD_DOCUMENT_LIMIT", 5):
            with self.assertRaises(DeliveryError):
                self.client.send_document(self.artifact, Destination("42"), "x")

    def test_test_message(self):
        result = self.client.test()
        self.assertEqual(result["message_id"], 9)
        self.assertIn("/sendMessage", self.server.captured["path"])


if __name__ == "__main__":
    unittest.main()
