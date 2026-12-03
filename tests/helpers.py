"""Test fixtures: a tiny synthetic APK with a real binary AndroidManifest.xml."""
from __future__ import annotations

import struct
import zipfile
from pathlib import Path


def _string_pool(strings: list[str]) -> bytes:
    data = bytearray()
    offsets = []
    for value in strings:
        offsets.append(len(data))
        raw = value.encode("utf-16-le")
        data += struct.pack("<H", len(raw) // 2)
        data += raw
        data += b"\x00\x00"
    while len(data) % 4:
        data += b"\x00"
    strings_start = 28 + 4 * len(strings)
    chunk_size = strings_start + len(data)
    header = struct.pack("<HHI", 0x0001, 28, chunk_size)
    header += struct.pack("<IIIII", len(strings), 0, 0, strings_start, 0)
    return header + b"".join(struct.pack("<I", offset) for offset in offsets) + bytes(data)


def _start_element(name_index: int, attributes: list[tuple[str, int, int, int]]) -> bytes:
    payload = bytearray()
    for _name, name_idx, data_type, value in attributes:
        payload += struct.pack("<IIIHBBI", 0xFFFFFFFF, name_idx, 0xFFFFFFFF, 8, 0, data_type, value)
    ext = struct.pack("<II", 0xFFFFFFFF, name_index)
    ext += struct.pack("<HHHHHH", 20, 20, len(attributes), 0, 0, 0)
    chunk_size = 16 + len(ext) + len(payload)
    chunk = struct.pack("<HHI", 0x0102, 16, chunk_size)
    chunk += struct.pack("<II", 0, 0)  # lineNumber, comment
    return chunk + ext + bytes(payload)


def build_manifest(
    package: str = "com.example.app",
    version_name: str = "1.2.3",
    version_code: int = 123,
    split: str | None = None,
) -> bytes:
    strings = ["manifest", "package", package, "versionName", version_name, "versionCode", "split"]
    if split:
        strings.append(split)
    indexes = {value: index for index, value in enumerate(strings)}
    attrs = [
        ("package", indexes["package"], 0x03, indexes[package]),
        ("versionName", indexes["versionName"], 0x03, indexes[version_name]),
        ("versionCode", indexes["versionCode"], 0x10, version_code),
    ]
    if split:
        attrs.append(("split", indexes["split"], 0x03, indexes[split]))
    body = _string_pool(strings) + _start_element(indexes["manifest"], attrs)
    return struct.pack("<HHI", 0x0003, 8, len(body) + 8) + body


def make_apk(
    path: str | Path,
    *,
    package: str = "com.example.app",
    version_name: str = "1.2.3",
    version_code: int = 123,
    abis: tuple[str, ...] = ("arm64-v8a",),
    split: str | None = None,
) -> Path:
    path = Path(path)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("AndroidManifest.xml", build_manifest(package, version_name, version_code, split))
        for abi in abis:
            zf.writestr(f"lib/{abi}/libexample.so", b"\x7fELF" + b"\x00" * 32)
        zf.writestr("classes.dex", b"dex\n035\x00" + b"\x00" * 32)
    return path


def make_bundle(path: str | Path, *, package: str = "com.example.app", version_name: str = "1.2.3") -> Path:
    path = Path(path)
    base = path.with_suffix(".base.apk")
    make_apk(base, package=package, version_name=version_name, abis=("arm64-v8a",))
    config = path.with_suffix(".config.apk")
    with zipfile.ZipFile(base, "r") as zf:
        base_bytes = zf.read("AndroidManifest.xml")
    with zipfile.ZipFile(config, "w") as zf:
        zf.writestr("AndroidManifest.xml", base_bytes)
        zf.writestr("lib/arm64-v8a/libexample.so", b"\x7fELF" + b"\x00" * 16)
    with zipfile.ZipFile(path, "w") as zf:
        zf.write(base, "base.apk")
        zf.write(config, "config.arm64_v8a.apk")
    base.unlink(missing_ok=True)
    config.unlink(missing_ok=True)
    return path
