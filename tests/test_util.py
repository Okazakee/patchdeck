import os
import tempfile
import unittest
from pathlib import Path

from app.util import (
    atomic_write,
    human_size,
    is_private_ip,
    redact,
    safe_filename,
    sort_versions,
    validate_url,
    version_key,
)


class UtilTests(unittest.TestCase):
    def test_version_order(self):
        values = ["1.2.9", "1.2.10", "1.2", "21.30.216", "21.30.216-SECONDARY", "9.30.53"]
        self.assertEqual(sort_versions(values), ["21.30.216-SECONDARY", "21.30.216", "9.30.53", "1.2.10", "1.2.9", "1.2"])
        self.assertGreater(version_key("1.2.10"), version_key("1.2.9"))
        self.assertGreater(version_key("1.2.3-beta"), version_key("1.2.3"))

    def test_safe_filename(self):
        self.assertEqual(safe_filename("../../evil name.apk"), "evil_name.apk")
        self.assertEqual(safe_filename(""), "file")
        self.assertLessEqual(len(safe_filename("x" * 500)), 180)

    def test_private_url_rejected_by_default(self):
        with self.assertRaises(ValueError):
            validate_url("http://127.0.0.1:8080/x")
        self.assertTrue(validate_url("http://127.0.0.1:8080/x", allow_private=True).startswith("http://127.0.0.1"))
        self.assertTrue(is_private_ip("10.0.0.1"))

    def test_redact(self):
        text = "Authorization: Bearer abcdef password=hunter2 123456:ABCdefGhijklmnopqrstuvwxyz"
        cleaned = redact(text)
        self.assertNotIn("hunter2", cleaned)
        self.assertNotIn("123456:ABCdefGhijklmnopqrstuvwxyz", cleaned)

    def test_atomic_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "value.txt"
            atomic_write(path, "hello")
            self.assertEqual(path.read_text(), "hello")

    def test_human_size(self):
        self.assertEqual(human_size(0), "0 B")
        self.assertIn("MB", human_size(2 * 1024 * 1024))


if __name__ == "__main__":
    unittest.main()
