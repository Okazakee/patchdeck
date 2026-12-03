import tempfile
import unittest
import zipfile
from pathlib import Path

from app.apk import ApkError, inspect_apk, parse_binary_xml
from tests.helpers import build_manifest, make_apk, make_bundle


class ApkTests(unittest.TestCase):
    def test_binary_manifest_roundtrip(self):
        attrs = parse_binary_xml(build_manifest("com.example.app", "1.2.3", 123))
        self.assertEqual(attrs["package"], "com.example.app")
        self.assertEqual(attrs["versionName"], "1.2.3")
        self.assertEqual(attrs["versionCode"], 123)

    def test_inspect_standalone_apk(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = make_apk(Path(tmp) / "app.apk", abis=("arm64-v8a", "armeabi-v7a"))
            info = inspect_apk(path)
            self.assertEqual(info.kind, "apk")
            self.assertEqual(info.package, "com.example.app")
            self.assertEqual(info.version_name, "1.2.3")
            self.assertEqual(info.version_code, 123)
            self.assertEqual(info.abis, ["arm64-v8a", "armeabi-v7a"])
            self.assertFalse(info.split)

    def test_inspect_split_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = make_apk(Path(tmp) / "split.apk", split="config.arm64_v8a")
            info = inspect_apk(path)
            self.assertTrue(info.split)
            self.assertEqual(info.raw_manifest["split"], "config.arm64_v8a")

    def test_inspect_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = make_bundle(Path(tmp) / "app.apkm")
            info = inspect_apk(path)
            self.assertEqual(info.kind, "bundle")
            self.assertTrue(info.split)
            self.assertEqual(info.base_entry, "base.apk")
            self.assertIn("arm64-v8a", info.abis)
            self.assertIn("config.arm64_v8a.apk", info.inner_apks)

    def test_invalid_zip_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.apk"
            path.write_bytes(b"not a zip")
            with self.assertRaises(ApkError):
                inspect_apk(path)

    def test_zip_without_manifest_or_apk_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "empty.zip"
            with zipfile.ZipFile(path, "w") as zf:
                zf.writestr("readme.txt", "hi")
            with self.assertRaises(ApkError):
                inspect_apk(path)


if __name__ == "__main__":
    unittest.main()
