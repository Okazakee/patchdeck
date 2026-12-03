import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Config
from app.db import Database
from app.providers import ArchiveOrgProvider, Candidate, ProviderManager, parse_arch_prefs


class ProviderTests(unittest.TestCase):
    def test_parse_arch_prefs(self):
        self.assertEqual(parse_arch_prefs("auto"), ["arm64-v8a", "armeabi-v7a", "x86_64", "x86"])
        self.assertEqual(parse_arch_prefs("universal"), [])
        self.assertEqual(parse_arch_prefs("arm64-v8a,x86"), ["arm64-v8a", "x86"])

    def test_archive_filename_parsing(self):
        provider = ArchiveOrgProvider()
        files = {
            "files": [
                {
                    "name": "apks/com.google.android.apps.youtube.music/com.google.android.apps.youtube.music-9.30.53-arm64-v8a.apk",
                    "size": "100",
                },
                {
                    "name": "apks/com.google.android.youtube/com.google.android.youtube-21.30.216-all.apk",
                    "size": "200",
                },
                {
                    "name": "apks/com.reddit.frontpage/com.reddit.frontpage-2026.40.0-all.apkm",
                    "size": "300",
                },
            ]
        }
        with patch("app.providers.http_json", return_value=files):
            music = provider.find("com.google.android.apps.youtube.music", {"9.30.53"}, ["arm64-v8a"])
            self.assertEqual(len(music), 1)
            self.assertEqual(music[0].version, "9.30.53")
            self.assertEqual(music[0].arch, "arm64-v8a")
            self.assertEqual(music[0].kind, "apk")

            youtube = provider.find("com.google.android.youtube", {"21.30.216"}, ["arm64-v8a"])
            self.assertEqual(youtube[0].arch, None)
            self.assertEqual(youtube[0].kind, "apk")

            reddit = provider.find("com.reddit.frontpage", {"2026.40.0"}, ["arm64-v8a"])
            self.assertEqual(reddit[0].kind, "bundle")

    def test_apkpure_accepts_release_channel_versions(self):
        from app.providers import ApkPureProvider

        provider = ApkPureProvider()
        with patch.object(
            provider,
            "_fetch_versions",
            return_value=[
                {"version": "2026.11.20-release", "version_code": 381130},
                {"version": "2026.11.19-SECONDARY", "version_code": 381129},
            ],
        ):
            candidates = provider.find(
                "com.example.app",
                {"2026.11.20-release", "2026.11.19-SECONDARY"},
                ["arm64-v8a"],
                app_name="Example",
                apk_file_type="APKM",
            )
        self.assertEqual([candidate.version for candidate in candidates], ["2026.11.20-release"])

    def test_apk_required_filters_bundles(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config.from_env(Path(tmp) / "data")
            db = Database(cfg.db_path)
            db.init()
            manager = ProviderManager(cfg, db)
            manager.archive.find = lambda *args, **kwargs: [
                Candidate("archive_org", "com.example.app", "1.0", None, "arm64-v8a", "u", "a.apk", "apk"),
                Candidate("archive_org", "com.example.app", "1.0", None, None, "u2", "b.apkm", "bundle"),
            ]
            manager.apkpure.find = lambda *args, **kwargs: []
            candidates = manager.find(
                package="com.example.app",
                versions=["1.0"],
                arch_prefs=["arm64-v8a"],
                apk_file_type="APK_REQUIRED",
                app_name="Example",
            )
            self.assertEqual([candidate.kind for candidate in candidates], ["apk"])

    def test_apkm_prefers_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config.from_env(Path(tmp) / "data")
            db = Database(cfg.db_path)
            db.init()
            manager = ProviderManager(cfg, db)
            manager.archive.find = lambda *args, **kwargs: [
                Candidate("archive_org", "com.example.app", "1.0", None, "arm64-v8a", "u", "a.apk", "apk"),
                Candidate("archive_org", "com.example.app", "1.0", None, None, "u2", "b.apkm", "bundle"),
            ]
            manager.apkpure.find = lambda *args, **kwargs: []
            candidates = manager.find(
                package="com.example.app",
                versions=["1.0"],
                arch_prefs=["arm64-v8a"],
                apk_file_type="APKM",
                app_name="Example",
            )
            self.assertEqual(candidates[0].kind, "bundle")


if __name__ == "__main__":
    unittest.main()
