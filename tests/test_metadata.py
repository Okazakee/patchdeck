import unittest

from app.metadata import (
    allowed_versions,
    build_fingerprint,
    custom_selection,
    default_selection,
    normalize_catalog,
    selection_keys,
    validate_options,
    version_conflicts,
)

PACKAGE = "com.example.app"


def targets(*versions, experimental=False):
    return [{"version": version, "experimental": experimental, "version_code": None, "min_sdk": None} for version in versions]


def catalog():
    def pkg(version_list):
        return {
            PACKAGE: {
                "name": "Example",
                "apk_file_type": "APK_REQUIRED",
                "signatures": ["aa"],
                "targets": version_list,
            }
        }

    return {
        "bundle_version": "1.0",
        "bundle_sha256": "abc",
        "packages": {PACKAGE: {"name": "Example", "apk_file_type": "APK_REQUIRED", "signatures": ["aa"]}},
        "patches": [
            {
                "index": 0,
                "name": "Core",
                "description": "core",
                "default": True,
                "packages": pkg(targets("2.0", "1.0")),
                "options": [
                    {
                        "key": "flag",
                        "title": "Flag",
                        "description": None,
                        "required": False,
                        "type": "kotlin.Boolean",
                        "default": True,
                        "values": None,
                    }
                ],
            },
            {
                "index": 1,
                "name": "Universal",
                "description": "universal",
                "default": True,
                "packages": {},
                "options": [],
            },
            {
                "index": 2,
                "name": "Spoof signature",
                "description": "universal",
                "default": True,
                "packages": {},
                "options": [],
            },
            {
                "index": 3,
                "name": "Spoof signature",
                "description": "app specific",
                "default": True,
                "packages": pkg(targets("2.0", "1.0")),
                "options": [],
            },
        ],
    }


class MetadataTests(unittest.TestCase):
    def test_default_selection_prefers_package_specific_duplicate(self):
        result = default_selection(catalog(), PACKAGE)
        names = [(entry["patch"]["name"], entry["patch"]["index"]) for entry in result["selected"]]
        self.assertIn(("Spoof signature", 3), names)
        self.assertNotIn(("Spoof signature", 2), names)
        self.assertEqual(len(result["disabled"]), 1)  # universal duplicate

    def test_allowed_versions_intersection(self):
        result = default_selection(catalog(), PACKAGE)
        versions, constraints = allowed_versions(result["selected"], PACKAGE)
        self.assertEqual(versions, ["2.0", "1.0"])
        self.assertIn("Core", [item["name"] for item in constraints])
        self.assertEqual(version_conflicts(result["selected"], PACKAGE), [])

    def test_custom_selection_respects_disabled_and_reports_missing(self):
        stored = {
            "patches": {
                "Spoof signature [package #3]": {"enabled": False},
                "does-not-exist": {"enabled": True},
            }
        }
        result = custom_selection(catalog(), PACKAGE, stored)
        selected_names = [entry["patch"]["name"] for entry in result["selected"]]
        self.assertNotIn("Spoof signature", selected_names)
        self.assertIn("does-not-exist", result["missing"])

    def test_custom_selection_keeps_options(self):
        stored = {"patches": {"Core": {"enabled": True, "options": {"flag": False}}}}
        result = custom_selection(catalog(), PACKAGE, stored)
        core = next(entry for entry in result["selected"] if entry["patch"]["name"] == "Core")
        self.assertEqual(core["options"]["flag"], False)
        self.assertEqual(core["key"], "Core")

    def test_option_validation(self):
        patch = catalog()["patches"][0]
        values, errors = validate_options(patch, {"flag": "false"})
        self.assertEqual(values["flag"], False)
        self.assertEqual(errors, [])
        _, errors = validate_options(patch, {"flag": "not-a-bool"})
        self.assertTrue(errors)

    def test_fingerprint_is_deterministic_and_sensitive(self):
        result = default_selection(catalog(), PACKAGE)
        sources = [{"source_id": 1, "bundle_sha256": "abc", "bundle_version": "1.0"}]
        one = build_fingerprint(
            package=PACKAGE,
            app_version="2.0",
            arch="arm64-v8a",
            mode="default",
            sources=sources,
            selected=result["selected"],
            cli_version="2.6.3",
            cert_sha256="cert",
        )
        two = build_fingerprint(
            package=PACKAGE,
            app_version="2.0",
            arch="arm64-v8a",
            mode="default",
            sources=sources,
            selected=list(reversed(result["selected"])),
            cli_version="2.6.3",
            cert_sha256="cert",
        )
        self.assertEqual(one, two)
        three = build_fingerprint(
            package=PACKAGE,
            app_version="1.0",
            arch="arm64-v8a",
            mode="default",
            sources=sources,
            selected=result["selected"],
            cli_version="2.6.3",
            cert_sha256="cert",
        )
        self.assertNotEqual(one, three)

    def test_experimental_only_patch_is_skipped_by_default(self):
        data = catalog()
        data["patches"][0]["packages"][PACKAGE]["targets"] = targets("9.0", experimental=True)
        result = default_selection(data, PACKAGE)
        self.assertNotIn("Core", [entry["patch"]["name"] for entry in result["selected"]])
        self.assertTrue(any("experimental" in warning for warning in result["warnings"]))

    def test_normalize_merges_json_indexes_and_keeps_duplicates(self):
        json_meta = {
            "version": "1.0",
            "patches": [
                {
                    "name": "Core",
                    "description": "from json",
                    "default": True,
                    "compatiblePackages": [
                        {
                            "packageName": PACKAGE,
                            "name": "Example",
                            "apkFileType": "APK_REQUIRED",
                            "targets": [{"version": "2.0", "isExperimental": False}],
                            "signatures": ["aa"],
                        }
                    ],
                    "options": [],
                },
                {
                    "name": "Spoof signature",
                    "description": "universal",
                    "default": True,
                    "compatiblePackages": [],
                    "options": [],
                },
                {
                    "name": "Spoof signature",
                    "description": "app specific",
                    "default": True,
                    "compatiblePackages": [
                        {
                            "packageName": PACKAGE,
                            "name": "Example",
                            "apkFileType": "APK_REQUIRED",
                            "targets": [{"version": "2.0", "isExperimental": False}],
                            "signatures": ["aa"],
                        }
                    ],
                    "options": [],
                },
            ],
        }
        parsed = [
            {
                "index": 0,
                "name": "Core",
                "description": "from cli",
                "default": True,
                "packages": {PACKAGE: {"targets": [{"version": "2.0"}], "apk_file_type": None, "signatures": []}},
                "options": [],
            },
            {
                "index": 1,
                "name": "Spoof signature",
                "description": "universal",
                "default": True,
                "packages": {},
                "options": [],
            },
            {
                "index": 2,
                "name": "Spoof signature",
                "description": "app specific",
                "default": True,
                "packages": {PACKAGE: {"targets": [{"version": "2.0"}], "apk_file_type": None, "signatures": []}},
                "options": [],
            },
        ]
        normalized = normalize_catalog(
            bundle_version="1.0",
            json_metadata=json_meta,
            parsed_patches=parsed,
        )
        self.assertEqual(normalized["patch_count"], 3)
        core = next(item for item in normalized["patches"] if item["name"] == "Core")
        self.assertEqual(core["index"], 0)
        self.assertEqual(core["description"], "from json")
        self.assertEqual(normalized["packages"][PACKAGE]["apk_file_type"], "APK_REQUIRED")
        self.assertEqual(len(selection_keys([item for item in normalized["patches"] if item["name"] == "Spoof signature"])), 2)


if __name__ == "__main__":
    unittest.main()
