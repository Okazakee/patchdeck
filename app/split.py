"""Split APK support: detect split bases and turn them into a universal APK.

The service's patcher receives the base APK from a split bundle (XAPK/APKM).
If that base declares required split types, a standalone install fails with
INSTALL_FAILED_MISSING_SPLIT.  This module adds the ABI native libraries from
the bundle to the patched base, removes the split requirements from the binary
manifest, enables native-library extraction and re-signs the result.
"""
from __future__ import annotations

import copy
import os
import struct
import subprocess
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .apk import ApkError, ApkInfo, _StringPool, extract_base_apk, inspect_apk

SPLIT_MANIFEST_ATTRS = ("requiredSplitTypes", "splitTypes", "isSplitRequired")
NATIVE_EXTRACT_ATTR = "extractNativeLibs"


@dataclass
class SplitBundle:
    path: Path
    base_entry: str
    split_entries: list[str]


def requires_splits(info: ApkInfo) -> bool:
    """Return True when the base APK declares required split types."""
    attrs = info.raw_manifest or {}
    required = str(attrs.get("requiredSplitTypes") or "").strip()
    split_types = str(attrs.get("splitTypes") or "").strip()
    return bool(required or split_types or attrs.get("isSplitRequired"))


def _read_chunks(data: bytes) -> tuple[_StringPool, list[tuple[int, int, int, int]]]:
    if len(data) < 8:
        raise ApkError("AndroidManifest.xml is too short")
    chunk_type, header_size, total_size = struct.unpack_from("<HHI", data, 0)
    if chunk_type != 0x0003:
        raise ApkError("AndroidManifest.xml is not binary XML")
    end = min(total_size, len(data))
    pos = header_size
    pool: _StringPool | None = None
    chunks: list[tuple[int, int, int, int]] = []
    while pos + 8 <= end:
        ctype, cheader, csize = struct.unpack_from("<HHI", data, pos)
        if csize < 8 or pos + csize > end:
            break
        if ctype == 0x0001 and pool is None:
            pool = _StringPool(data, pos)
        chunks.append((pos, ctype, cheader, csize))
        pos += csize
    if pool is None:
        raise ApkError("AndroidManifest.xml has no string pool")
    return pool, chunks


def _edit_start_element(
    data: bytes,
    pos: int,
    cheader: int,
    csize: int,
    pool: _StringPool,
    remove_attrs: set[str],
    bool_attrs: dict[str, bool],
) -> bytes | None:
    ext = pos + cheader
    if ext + 20 > pos + csize:
        return None
    try:
        name_idx = struct.unpack_from("<I", data, ext + 4)[0]
        element_name = pool.get(name_idx) or ""
        attr_start, attr_size, attr_count = struct.unpack_from("<HHH", data, ext + 8)
    except struct.error:
        return None
    attr_pos = ext + attr_start
    if attr_size < 20 or attr_pos + attr_count * attr_size > pos + csize:
        return None
    if element_name not in ("manifest", "application"):
        return None

    attrs: list[bytes] = []
    changed = False
    for index in range(attr_count):
        raw = data[attr_pos + index * attr_size:attr_pos + (index + 1) * attr_size]
        try:
            ans, aname, raw_value, tsize, res0, dtype, tdata = struct.unpack_from("<IIIHBBI", raw, 0)
        except struct.error:
            attrs.append(raw)
            continue
        attr_name = pool.get(aname) or ""
        if attr_name in remove_attrs:
            changed = True
            continue
        if attr_name in bool_attrs:
            raw = struct.pack("<IIIHBBI", ans, aname, 0xFFFFFFFF, 8, 0, 0x12, 1 if bool_attrs[attr_name] else 0)
            raw = raw.ljust(attr_size, b"\x00")
            changed = True
        attrs.append(raw)
    if not changed:
        return None

    new_chunk = bytearray(data[pos:attr_pos])
    for raw in attrs:
        new_chunk.extend(raw)
    struct.pack_into("<I", new_chunk, 4, len(new_chunk))
    struct.pack_into("<H", new_chunk, cheader + 12, len(attrs))
    return bytes(new_chunk)


def edit_manifest(
    data: bytes,
    *,
    remove_attrs: set[str] | None = None,
    bool_attrs: dict[str, bool] | None = None,
) -> bytes:
    """Edit the binary AndroidManifest without apktool/aapt."""
    remove_attrs = remove_attrs or set()
    bool_attrs = bool_attrs or {}
    pool, chunks = _read_chunks(data)
    replacements: dict[int, bytes] = {}
    for pos, ctype, cheader, csize in chunks:
        if ctype != 0x0102:
            continue
        replacement = _edit_start_element(
            data, pos, cheader, csize, pool, remove_attrs, bool_attrs
        )
        if replacement is not None:
            replacements[pos] = replacement
    if not replacements:
        return data

    out = bytearray()
    cursor = 0
    for pos, _ctype, _cheader, csize in chunks:
        out.extend(data[cursor:pos])
        replacement = replacements.get(pos)
        if replacement is None:
            out.extend(data[pos:pos + csize])
        else:
            out.extend(replacement)
        cursor = pos + csize
    out.extend(data[cursor:])
    struct.pack_into("<I", out, 4, len(out))
    return bytes(out)


def split_entries(bundle_path: str | Path) -> SplitBundle:
    path = Path(bundle_path)
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        base = None
        for candidate in ("base.apk", "base-master.apk", "base_apk.apk"):
            for name in names:
                if name.lower().endswith(".apk") and name.rsplit("/", 1)[-1].lower() == candidate:
                    base = name
                    break
            if base:
                break
        if not base:
            apks = [name for name in names if name.lower().endswith(".apk")]
            non_config = [
                name for name in apks
                if not any(token in name.lower() for token in ("config.", "split_config", "split_"))
            ]
            base = non_config[0] if non_config else (apks[0] if apks else None)
        if not base:
            raise ApkError(f"{path} contains no base APK")
        splits = [name for name in names if name.lower().endswith(".apk") and name != base]
    return SplitBundle(path=path, base_entry=base, split_entries=splits)


def _extract_split(zf: zipfile.ZipFile, entry: str, dest_dir: Path) -> Path:
    # Keep the basename; config entries are normally unique.
    dest = dest_dir / Path(entry).name
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zf.open(entry) as src, open(dest, "wb") as out:
        while True:
            block = src.read(256 * 1024)
            if not block:
                break
            out.write(block)
    return dest


def find_abi_libs(
    bundle_path: str | Path,
    *,
    expected_abis: list[str],
    dest_dir: str | Path,
) -> tuple[dict[str, bytes], list[str]]:
    """Return {archive_name: bytes} for native libs in the matching ABI split."""
    bundle = split_entries(bundle_path)
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    libs: dict[str, bytes] = {}
    matched: list[str] = []
    with zipfile.ZipFile(bundle.path) as zf:
        for entry in bundle.split_entries:
            split_path = _extract_split(zf, entry, dest)
            try:
                info = inspect_apk(split_path)
            except ApkError:
                continue
            if info.abis and not any(abi in info.abis for abi in expected_abis):
                continue
            with zipfile.ZipFile(split_path) as split_zip:
                names = split_zip.namelist()
                for name in names:
                    if not name.startswith("lib/"):
                        continue
                    parts = name.split("/")
                    if len(parts) < 3:
                        continue
                    abi = parts[1]
                    if expected_abis and abi not in expected_abis:
                        continue
                    libs[name] = split_zip.read(name)
            if any(name.startswith("lib/") for name in names):
                matched.append(entry)
    return libs, matched


def repack_universal(
    base_apk: str | Path,
    bundle_path: str | Path,
    dest: str | Path,
    *,
    expected_abis: list[str],
) -> Path:
    """Merge ABI libraries and split requirements into a standalone APK."""
    base = Path(base_apk)
    bundle = Path(bundle_path)
    dest = Path(dest)
    with zipfile.ZipFile(base) as zf:
        manifest = zf.read("AndroidManifest.xml")
    new_manifest = edit_manifest(
        manifest,
        remove_attrs=set(SPLIT_MANIFEST_ATTRS),
        bool_attrs={NATIVE_EXTRACT_ATTR: True},
    )
    libs, _matched = find_abi_libs(bundle, expected_abis=expected_abis, dest_dir=dest.parent / "splits")

    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(base) as zin, zipfile.ZipFile(dest, "w") as zout:
        existing = set(zin.namelist())
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "AndroidManifest.xml":
                data = new_manifest
            zout.writestr(item, data)
        for name, data in libs.items():
            if name in existing:
                # Do not duplicate a library already present in the base.
                continue
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zout.writestr(info, data)
    return dest


def sign_apk(
    *,
    java: str,
    apksigner_jar: str | Path,
    keystore_path: str | Path,
    keystore_password: str,
    keystore_alias: str,
    input_apk: str | Path,
    output_apk: str | Path,
) -> None:
    proc = subprocess.run(
        [
            java,
            "-jar",
            str(apksigner_jar),
            "sign",
            "--ks",
            str(keystore_path),
            "--ks-pass",
            "pass:" + keystore_password,
            "--ks-key-alias",
            keystore_alias,
            "--key-pass",
            "pass:" + keystore_password,
            "--out",
            str(output_apk),
            str(input_apk),
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if proc.returncode != 0:
        raise ApkError(f"apksigner failed: {(proc.stderr or proc.stdout).strip()[-1000:]}")


def universalize_apk(
    base_apk: str | Path,
    bundle_path: str | Path,
    dest: str | Path,
    *,
    expected_abis: list[str],
    java: str,
    apksigner_jar: str | Path,
    keystore_path: str | Path,
    keystore_password: str,
    keystore_alias: str,
) -> Path:
    unsigned = Path(str(dest) + ".unsigned")
    repack_universal(base_apk, bundle_path, unsigned, expected_abis=expected_abis)
    try:
        sign_apk(
            java=java,
            apksigner_jar=apksigner_jar,
            keystore_path=keystore_path,
            keystore_password=keystore_password,
            keystore_alias=keystore_alias,
            input_apk=unsigned,
            output_apk=dest,
        )
    finally:
        try:
            unsigned.unlink()
        except OSError:
            pass
    return Path(dest)
