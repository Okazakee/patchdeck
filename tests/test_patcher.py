import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from app.config import Config
from app.metadata import parse_patch_list_text
from app.patcher import MorpheCli, read_mpp_manifest
from app.util import RunResult

SAMPLE = """INFO: Morphe data root: /tmp
INFO: Index: 0
Name: Core patch
Description: Does core things
Enabled: true
Options:
\tTitle: Flag
\tDescription: Toggle it
\tRequired: false
\tKey: flag
\tDefault: true
\tType: Boolean

Compatible packages:
\tPackage name: com.example.app
\tCompatible versions:
\t\t2.0
\t\t1.0

Index: 1
Name: Universal
Description: Works anywhere
Enabled: false

Compatible packages:
"""


class PatcherTests(unittest.TestCase):
    def test_parse_patch_list_text(self):
        patches = parse_patch_list_text(SAMPLE)
        self.assertEqual(len(patches), 2)
        core, universal = patches
        self.assertEqual(core["index"], 0)
        self.assertEqual(core["name"], "Core patch")
        self.assertTrue(core["default"])
        self.assertEqual(core["packages"]["com.example.app"]["targets"][0]["version"], "2.0")
        self.assertEqual(core["options"][0]["key"], "flag")
        self.assertIs(core["options"][0]["default"], True)
        self.assertEqual(universal["index"], 1)
        self.assertFalse(universal["default"])
        self.assertEqual(universal["packages"], {})

    def test_read_mpp_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.mpp"
            with zipfile.ZipFile(path, "w") as zf:
                zf.writestr(
                    "META-INF/MANIFEST.MF",
                    "Manifest-Version: 1.0\r\nName: Test Patches\r\nVersion: 1.2.3\r\n"
                    "Patcher-Version: 2.5.0\r\n\r\n",
                )
            manifest = read_mpp_manifest(path)
            self.assertEqual(manifest["Name"], "Test Patches")
            self.assertEqual(manifest["Version"], "1.2.3")
            self.assertEqual(manifest["Patcher-Version"], "2.5.0")

    def test_patch_command_uses_indexes_and_keystore(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jar = root / "morphe.jar"
            jar.write_bytes(b"fake")
            cfg = Config.from_env(root / "data")
            cfg.cli_jar = jar
            cfg.java_opts = []
            cli = MorpheCli(cfg)
            captured = {}

            def fake_run(cmd, **kwargs):
                captured["cmd"] = cmd
                return RunResult(0, 1.0, 10.0, False, "")

            with patch("app.patcher.run_logged", side_effect=fake_run), patch(
                "app.patcher.read_json", return_value={"success": True}
            ):
                result, parsed = cli.patch(
                    sources=[{"id": 1, "bundle_path": "/tmp/source.mpp"}],
                    selected=[{"source_id": 1, "patch": {"name": "A", "index": 5}, "options": {}}],
                    disabled=[{"source_id": 1, "index": 7}],
                    input_apk=root / "in.apk",
                    output_apk=root / "out.apk",
                    result_path=root / "result.json",
                    options_path=root / "options.json",
                    temp_path=root / "tmp",
                    archs=["arm64-v8a"],
                    keystore_path=root / "ks.jks",
                    keystore_password="secret",
                    keystore_alias="patchdeck",
                    log_path=root / "job.log",
                    timeout=60,
                )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(parsed["success"], True)
            cmd = captured["cmd"]
            self.assertIn("-p", cmd)
            self.assertIn("/tmp/source.mpp", cmd)
            self.assertIn("--ei", cmd)
            self.assertIn("5", cmd)
            self.assertIn("--di", cmd)
            self.assertIn("7", cmd)
            self.assertIn("--exclusive", cmd)
            self.assertIn("--striplibs", cmd)
            self.assertIn("arm64-v8a", cmd)
            self.assertIn("--keystore-entry-alias", cmd)
            self.assertIn("patchdeck", cmd)
            self.assertEqual(cmd[-1], str(root / "in.apk"))


if __name__ == "__main__":
    unittest.main()
