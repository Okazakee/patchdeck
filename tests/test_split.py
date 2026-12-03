"""Split APK support helpers."""
from __future__ import annotations

import unittest

from app.apk import ApkInfo
from app.split import requires_splits


def info(attrs: dict) -> ApkInfo:
    return ApkInfo(
        path="base.apk",
        kind="apk",
        package="com.example.app",
        version_name="1.0",
        version_code=1,
        raw_manifest=attrs,
    )


class SplitSupportTests(unittest.TestCase):
    def test_required_split_types(self):
        self.assertTrue(requires_splits(info({"requiredSplitTypes": "base__abi,base__density"})))
        self.assertTrue(requires_splits(info({"splitTypes": "config.arm64_v8a"})))
        self.assertTrue(requires_splits(info({"isSplitRequired": True})))

    def test_universal_apk_is_not_split(self):
        self.assertFalse(requires_splits(info({"versionName": "1.0"})))
