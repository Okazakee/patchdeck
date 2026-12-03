import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from app.api import Api, AppContext, create_server
from app.config import Config
from app.db import Database
from app.jobs import JobRunner
from app.patcher import MorpheCli
from app.pipeline import Pipeline
from app.providers import ProviderManager
from app.sources import SourceManager
from app.telegram import TelegramClient


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = Config.from_env(Path(cls.tmp.name) / "data")
        cls.cfg.bind = "127.0.0.1"
        cls.cfg.port = 0
        cls.db = Database(cls.cfg.db_path)
        cls.db.init()
        cli = MorpheCli(cls.cfg)
        sources = SourceManager(cls.cfg, cls.db, cli)
        providers = ProviderManager(cls.cfg, cls.db)
        telegram = TelegramClient(cls.cfg, cls.db)
        pipeline = Pipeline(cls.cfg, cls.db, sources, providers, cli, telegram)
        runner = JobRunner(cls.cfg, cls.db, pipeline)
        ctx = AppContext(
            cfg=cls.cfg,
            db=cls.db,
            cli=cli,
            sources=sources,
            providers=providers,
            telegram=telegram,
            pipeline=pipeline,
            runner=runner,
            scheduler=None,
        )
        cls.api = Api(ctx)
        cls.server = create_server(cls.api)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def request(self, method, path, body=None, token=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {self.cfg.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        payload = response.read()
        conn.close()
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            parsed = payload
        return response.status, parsed

    def test_health_is_public(self):
        status, data = self.request("GET", "/api/health", token=False)
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "ok")
        self.assertIn("cli_version", data)

    def test_profiles_requires_auth(self):
        status, _ = self.request("GET", "/api/profiles", token=False)
        self.assertEqual(status, 401)
        status, _ = self.request("GET", "/api/profiles", token=False)
        self.assertEqual(status, 401)

    def test_wrong_token_rejected(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/profiles", headers={"Authorization": "Bearer wrong"})
        response = conn.getresponse()
        self.assertEqual(response.status, 401)
        conn.close()

    def test_create_and_read_profile(self):
        status, data = self.request(
            "POST",
            "/api/profiles",
            {
                "name": "Example",
                "package": "com.example.app",
                "source_ids": [],
                "channel": "stable",
                "arch": "arm64-v8a",
                "schedule": "manual",
                "patch_mode": "default",
            },
        )
        self.assertEqual(status, 201)
        profile_id = data["profile"]["id"]
        status, data = self.request("GET", f"/api/profiles/{profile_id}")
        self.assertEqual(status, 200)
        self.assertEqual(data["profile"]["name"], "Example")
        self.assertEqual(data["profile"]["schedule"], "manual")
        status, data = self.request("GET", "/api/dashboard")
        self.assertEqual(status, 200)
        self.assertTrue(any(profile["id"] == profile_id for profile in data["profiles"]))

    def test_update_profile_schedule(self):
        status, data = self.request(
            "POST",
            "/api/profiles",
            {
                "name": "Scheduled",
                "package": "com.example.scheduled",
                "source_ids": [],
                "channel": "stable",
                "arch": "arm64-v8a",
                "schedule": "manual",
                "patch_mode": "default",
            },
        )
        self.assertEqual(status, 201)
        profile_id = data["profile"]["id"]
        status, data = self.request(
            "PATCH",
            f"/api/profiles/{profile_id}",
            {"schedule": "monthly", "schedule_time": "04:00", "timezone": "Europe/Rome"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["profile"]["schedule"], "monthly")
        self.assertIsNotNone(data["profile"]["next_run_at"])

    def test_static_index(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/")
        response = conn.getresponse()
        body = response.read()
        self.assertEqual(response.status, 200)
        self.assertIn(b"PatchDeck", body)
        conn.close()


if __name__ == "__main__":
    unittest.main()
