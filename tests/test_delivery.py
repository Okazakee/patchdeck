"""Persistent delivery-ledger tests: no duplicate upload after restart/migration."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from app.config import Config
from app.db import Database
from app.pipeline import Pipeline
from app.telegram import DeliveryError, TelegramClient


def _pipeline(db: Database, telegram: TelegramClient) -> Pipeline:
    # The delivery path only needs these two collaborators; avoiding the full
    # constructor keeps this test independent from the Morphe CLI and keystore.
    pipeline = object.__new__(Pipeline)
    pipeline.db = db
    pipeline.telegram = telegram
    return pipeline


class DeliveryHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config.from_env(Path(self.tmp.name) / "data")
        self.db = Database(self.cfg.db_path)
        self.db.init()
        self.db.set_setting("telegram_enabled", "1")
        self.db.set_setting("telegram_token", "123456:TESTTOKEN")
        self.db.set_setting("telegram_chat_id", "-1001234567890")
        self.telegram = TelegramClient(self.cfg, self.db)
        now = "2026-12-03T12:00:00Z"
        self.profile_id = self.db.execute(
            "INSERT INTO profiles(name,package,created_at,updated_at) VALUES(?,?,?,?)",
            ("Example", "com.example.app", now, now),
        )
        self.artifact_path = Path(self.tmp.name) / "example.apk"
        self.artifact_path.write_bytes(b"fake apk content")
        self.artifact_id = self.db.execute(
            "INSERT INTO artifacts(profile_id,filename,path,size,sha256,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (self.profile_id, "example.apk", str(self.artifact_path), 16, "a" * 64, now),
        )
        self.profile = self.db.query_one("SELECT * FROM profiles WHERE id=?", (self.profile_id,))
        self.artifact = self.db.query_one("SELECT * FROM artifacts WHERE id=?", (self.artifact_id,))

    def tearDown(self):
        self.tmp.cleanup()

    def _deliver(self, pipeline: Pipeline):
        return pipeline.deliver(self.artifact, self.profile, lambda _line: None)

    def test_sent_upload_is_not_repeated_after_reopen(self):
        pipeline = _pipeline(self.db, self.telegram)
        pipeline.telegram.send_document = Mock(return_value={"message_id": 77})
        first = self._deliver(pipeline)
        self.assertEqual(first[0]["status"], "sent")
        self.assertEqual(pipeline.telegram.send_document.call_count, 1)

        # Simulate a new process opening the same persistent database.
        reopened = Database(self.cfg.db_path)
        reopened.init()
        pipeline2 = _pipeline(reopened, TelegramClient(self.cfg, reopened))
        pipeline2.telegram.send_document = Mock(return_value={"message_id": 78})
        second = self._deliver(pipeline2)
        self.assertTrue(second[0]["already_delivered"])
        self.assertEqual(second[0]["message_id"], "77")
        self.assertEqual(pipeline2.telegram.send_document.call_count, 0)

    def test_failed_delivery_can_be_retried(self):
        pipeline = _pipeline(self.db, self.telegram)
        pipeline.telegram.send_document = Mock(
            side_effect=[
                DeliveryError("temporary failure"),
                DeliveryError("temporary failure"),
                DeliveryError("temporary failure"),
                {"message_id": 88},
            ]
        )
        first = self._deliver(pipeline)
        self.assertEqual(first[0]["status"], "failed")
        second = self._deliver(pipeline)
        self.assertEqual(second[0]["status"], "sent")
        self.assertEqual(pipeline.telegram.send_document.call_count, 4)

    def test_interrupted_sending_state_is_not_auto_resent(self):
        history, state = self.db.claim_delivery(
            self.artifact, {"chat_id": "-1001234567890"}, "-1001234567890"
        )
        self.assertEqual(state, "claimed")
        pipeline = _pipeline(self.db, self.telegram)
        pipeline.telegram.send_document = Mock(return_value={"message_id": 99})
        result = self._deliver(pipeline)
        self.assertEqual(result[0]["status"], "skipped")
        self.assertEqual(pipeline.telegram.send_document.call_count, 0)
        self.assertEqual(self.db.get_delivery_history("a" * 64, "-1001234567890")["status"], "sending")

    def test_legacy_sent_delivery_is_backfilled(self):
        legacy_db = Database(Path(self.tmp.name) / "legacy.db")
        legacy_db.init()
        now = "2026-12-03T12:00:00Z"
        profile_id = legacy_db.execute(
            "INSERT INTO profiles(name,package,created_at,updated_at) VALUES(?,?,?,?)",
            ("Legacy", "com.example.legacy", now, now),
        )
        artifact_id = legacy_db.execute(
            "INSERT INTO artifacts(profile_id,filename,path,size,sha256,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (profile_id, "legacy.apk", str(self.artifact_path), 16, "b" * 64, now),
        )
        legacy_db.execute(
            "INSERT INTO deliveries(artifact_id,destination_json,status,attempts,message_id,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (artifact_id, json.dumps({"chat_id": "-100999"}), "sent", 1, "12", now, now),
        )
        legacy_db.init()  # the idempotent migration must backfill the ledger
        history = legacy_db.get_delivery_history("b" * 64, "-100999")
        self.assertIsNotNone(history)
        self.assertEqual(history["status"], "sent")
        self.assertEqual(history["message_id"], "12")

    def test_same_artifact_can_go_to_a_different_topic(self):
        pipeline = _pipeline(self.db, self.telegram)
        pipeline.telegram.send_document = Mock(return_value={"message_id": 100})
        self.profile["telegram_json"] = json.dumps(
            [{"chat_id": "-1001234567890", "message_thread_id": 7}]
        )
        result = self._deliver(pipeline)
        self.assertEqual(result[0]["status"], "sent")
        self.assertIsNotNone(self.db.get_delivery_history("a" * 64, "-1001234567890", "7"))
        self.assertIsNone(self.db.get_delivery_history("a" * 64, "-1001234567890", ""))


if __name__ == "__main__":
    unittest.main()
