"""Android APK inspection: binary manifest parsing, ABIs, bundles, signatures.

No aapt/apktool dependency. The binary XML parser implements the small subset
needed to read the <manifest> element (package, versionName, versionCode, split).
"""
from __future__ import annotations

import os
import re
import struct
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

KNOWN_ABIS = ("arm64-v8a", "armeabi-v7a", "armeabi", "x86_64", "x86", "mips", "mips64", "riscv64")


class ApkError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Binary XML


class _StringPool:
    def __init__(self, data: bytes, start: int):
        self.data = data
        self.strings: list[str] = []
        try:
            chunk_type, header_size, chunk_size = struct.unpack_from("<HHI", data, start)
            if chunk_type != 0x0001:
                raise ApkError("Not a string pool")
            count, style_count, flags, strings_start, styles_start = struct.unpack_from(
                "<IIIII", data, start + 8
            )
            utf8 = bool(flags & 0x100)
            offsets = struct.unpack_from(f"<{count}I", data, start + header_size) if count else ()
            for offset in offsets:
                pos = start + strings_start + offset
                if utf8:
                    length, pos = self._len8(pos)
                    _byte_length, pos = self._len8(pos)
                    raw = data[pos:pos + _byte_length]
                    self.strings.append(raw.decode("utf-8", "replace"))
                else:
                    length, pos = self._len16(pos)
                    raw = data[pos:pos + length * 2]
                    self.strings.append(raw.decode("utf-16-le", "replace"))
        except (struct.error, IndexError) as exc:
            raise ApkError(f"Invalid string pool: {exc}") from exc

    def _len8(self, pos: int) -> tuple[int, int]:
        value = self.data[pos]
        pos += 1
        if value & 0x80:
            value = ((value & 0x7F) << 8) | self.data[pos]
            pos += 1
        return value, pos

    def _len16(self, pos: int) -> tuple[int, int]:
        value = struct.unpack_from("<H", self.data, pos)[0]
        pos += 2
        if value & 0x8000:
            value = ((value & 0x7FFF) << 16) | struct.unpack_from("<H", self.data, pos)[0]
            pos += 2
        return value, pos

    def get(self, index: int) -> str | None:
        if 0 <= index < len(self.strings):
            return self.strings[index]
        return None


def _typed_value(data: bytes, pool: _StringPool, raw_value: int, data_type: int, value: int):
    if raw_value != 0xFFFFFFFF:
        text = pool.get(raw_value)
        if text is not None:
            return text
    if data_type == 0x03:
        return pool.get(value)
    if data_type == 0x12:
        return bool(value)
    if data_type == 0x10:
        return value - 0x100000000 if value >= 0x80000000 else value
    if data_type == 0x11:
        return value
    if data_type == 0x01:
        return f"@0x{value:08x}"
    if data_type == 0x04:
        return struct.unpack("<f", struct.pack("<I", value))[0]
    return value


def parse_binary_xml(data: bytes) -> dict:
    """Return attributes of the first <manifest> start element."""
    if len(data) < 8:
        raise ApkError("AndroidManifest.xml is too short")
    chunk_type, header_size, total_size = struct.unpack_from("<HHI", data, 0)
    if chunk_type != 0x0003:
        raise ApkError("AndroidManifest.xml is not binary XML")
    end = min(total_size, len(data))
    pos = header_size
    pool: _StringPool | None = None
    while pos + 8 <= end:
        ctype, cheader, csize = struct.unpack_from("<HHI", data, pos)
        if csize < 8 or pos + csize > end:
            break
        if ctype == 0x0001 and pool is None:
            pool = _StringPool(data, pos)
        elif ctype == 0x0102 and pool is not None:
            # ResXMLTree_node: header (8), lineNumber, comment; then attrExt.
            ext = pos + cheader
            try:
                ns, name_idx = struct.unpack_from("<II", data, ext)
                attribute_start, attribute_size, attribute_count = struct.unpack_from("<HHH", data, ext + 8)
            except struct.error:
                break
            name = pool.get(name_idx) or ""
            if name == "manifest":
                attrs = {}
                attr_pos = ext + attribute_start
                for _ in range(attribute_count):
                    if attr_pos + 20 > pos + csize:
                        break
                    ans, aname, raw, tsize, res0, dtype, tdata = struct.unpack_from(
                        "<IIIHBBI", data, attr_pos
                    )
                    attr_name = pool.get(aname) or ""
                    attrs[attr_name] = _typed_value(data, pool, raw, dtype, tdata)
                    attr_pos += attribute_size or 20
                return attrs
        pos += csize
    raise ApkError("No <manifest> element found in AndroidManifest.xml")


# ---------------------------------------------------------------------------
# APK / bundle inspection


@dataclass
class ApkInfo:
    path: str
    kind: str
    package: str
    version_name: str
    version_code: int | None
    abis: list[str] = field(default_factory=list)
    split: bool = False
    base_entry: str | None = None
    inner_apks: list[str] = field(default_factory=list)
    raw_manifest: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "kind": self.kind,
            "package": self.package,
            "version_name": self.version_name,
            "version_code": self.version_code,
            "abis": self.abis,
            "split": self.split,
            "base_entry": self.base_entry,
            "inner_apks": self.inner_apks,
        }


def _abis_from_names(names: list[str]) -> list[str]:
    abis = set()
    for name in names:
        match = re.match(r"^lib/([^/]+)/", name)
        if match and match.group(1) in KNOWN_ABIS:
            abis.add(match.group(1))
    return sorted(abis, key=lambda abi: KNOWN_ABIS.index(abi) if abi in KNOWN_ABIS else 99)


def _info_from_attrs(path: str, attrs: dict, names: list[str], entry: str | None = None, kind: str = "apk") -> ApkInfo:
    package = str(attrs.get("package") or "")
    version_name = str(attrs.get("versionName") or "")
    version_code = attrs.get("versionCode")
    if not package:
        raise ApkError(f"{path}: manifest has no package name")
    return ApkInfo(
        path=path,
        kind=kind,
        package=package,
        version_name=version_name,
        version_code=int(version_code) if isinstance(version_code, int) else None,
        abis=_abis_from_names(names),
        split=bool(attrs.get("split")),
        base_entry=entry,
        raw_manifest=attrs,
    )


def _parse_apk_bytes(path: str, data: bytes, entry: str | None = None, kind: str = "apk") -> ApkInfo:
    import io

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = zf.namelist()
            if "AndroidManifest.xml" not in names:
                raise ApkError(f"{path} has no AndroidManifest.xml")
            return _info_from_attrs(path, parse_binary_xml(zf.read("AndroidManifest.xml")), names, entry, kind)
    except zipfile.BadZipFile as exc:
        raise ApkError(f"{path} is not a valid ZIP/APK") from exc


def _choose_base_entry(names: list[str], zf: zipfile.ZipFile | None = None) -> str | None:
    apks = [name for name in names if name.lower().endswith(".apk")]
    if not apks:
        return None
    # Prefer a root-level base.apk / base-master.apk.
    for candidate in ("base.apk", "base-master.apk", "base_apk.apk"):
        for name in apks:
            if name.rsplit("/", 1)[-1].lower() == candidate:
                return name
    # XAPK usually stores <package>.apk as the base and config.*.apk as splits.
    non_config = [
        name
        for name in apks
        if not re.search(r"(^|/)(config\.|split_config|split_|config-)", name, re.I)
    ]
    if non_config:
        return non_config[0]
    return apks[0]


def inspect_apk(path: str | Path) -> ApkInfo:
    path = str(path)
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            if "AndroidManifest.xml" in names:
                return _info_from_attrs(
                    path,
                    parse_binary_xml(zf.read("AndroidManifest.xml")),
                    names,
                )
            if not any(name.lower().endswith(".apk") for name in names):
                raise ApkError(f"{path} is neither an APK nor a split APK bundle")
            base_entry = _choose_base_entry(names)
            if not base_entry:
                raise ApkError(f"{path} contains no base APK")
            base_data = zf.read(base_entry)
            info = _parse_apk_bytes(path, base_data, entry=base_entry, kind="bundle")
            info.split = True
            info.inner_apks = [name for name in names if name.lower().endswith(".apk")]
            abis = set(info.abis)
            for name in info.inner_apks:
                try:
                    inner = _parse_apk_bytes(path, zf.read(name), entry=name, kind="apk")
                    abis.update(inner.abis)
                except ApkError:
                    continue
            info.abis = sorted(abis, key=lambda abi: KNOWN_ABIS.index(abi) if abi in KNOWN_ABIS else 99)
            return info
    except zipfile.BadZipFile as exc:
        raise ApkError(f"{path} is not a valid ZIP/APK") from exc


def extract_base_apk(bundle_path: str | Path, dest: str | Path) -> Path:
    path = Path(bundle_path)
    dest = Path(dest)
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        if "AndroidManifest.xml" in names:
            raise ApkError("Not a split bundle")
        base_entry = _choose_base_entry(names)
        if not base_entry:
            raise ApkError("Bundle contains no base APK")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(base_entry) as src, open(dest, "wb") as out:
            while True:
                block = src.read(1024 * 256)
                if not block:
                    break
                out.write(block)
    return dest


_CERT_RE = re.compile(r"certificate SHA-256 digest:\s*([0-9a-fA-F:]+)")


def verify_apk_signature(
    path: str | Path,
    *,
    java: str = "java",
    apksigner_jar: str | Path,
    timeout: int = 120,
) -> dict:
    path = Path(path)
    target = path
    temp: str | None = None
    try:
        info = inspect_apk(path)
        if info.kind == "bundle":
            fd, temp = tempfile.mkstemp(prefix="base-", suffix=".apk")
            os.close(fd)
            extract_base_apk(path, temp)
            target = Path(temp)
        if not Path(apksigner_jar).exists():
            return {"verified": False, "cert_sha256": [], "error": "apksigner.jar is not available"}
        proc = subprocess.run(
            [java, "-jar", str(apksigner_jar), "verify", "--print-certs", str(target)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        certs = [match.group(1).replace(":", "").lower() for match in _CERT_RE.finditer(output)]
        verified = proc.returncode == 0 and bool(certs)
        return {
            "verified": verified,
            "cert_sha256": certs,
            "error": None if verified else (output.strip()[-800:] or f"apksigner exit {proc.returncode}"),
        }
    except Exception as exc:
        return {"verified": False, "cert_sha256": [], "error": str(exc)}
    finally:
        if temp:
            try:
                os.unlink(temp)
            except OSError:
                pass


def validate_source_apk(
    path: str | Path,
    *,
    expected_package: str,
    expected_version: str | None,
    expected_abis: list[str],
    expected_signatures: list[str] | None = None,
    apk_file_type: str | None = None,
    java: str = "java",
    apksigner_jar: str | Path | None = None,
) -> tuple[ApkInfo, list[str], dict]:
    """Return (info, warnings, signature_result) or raise ApkError."""
    info = inspect_apk(path)
    warnings: list[str] = []
    if info.package != expected_package:
        raise ApkError(f"Downloaded APK is for {info.package}, expected {expected_package}")
    if expected_version and info.version_name != expected_version:
        raise ApkError(f"Downloaded APK version is {info.version_name}, expected {expected_version}")
    if apk_file_type == "APK_REQUIRED" and info.kind == "bundle":
        raise ApkError("This patch source requires a standalone APK, but a split bundle was downloaded")
    if apk_file_type == "APKM" and info.kind == "apk":
        warnings.append("Upstream metadata expects a split APK; proceeding with a standalone APK")
    if expected_abis and info.abis:
        if not any(abi in info.abis for abi in expected_abis):
            raise ApkError(
                f"Downloaded APK contains ABIs {', '.join(info.abis)}, expected one of {', '.join(expected_abis)}"
            )
    signature_result = {"verified": False, "cert_sha256": [], "error": "not checked"}
    if apksigner_jar and Path(apksigner_jar).exists():
        signature_result = verify_apk_signature(path, java=java, apksigner_jar=apksigner_jar)
        if not signature_result["verified"]:
            warnings.append(f"APK signature could not be verified: {signature_result['error']}")
        elif expected_signatures:
            if not set(signature_result["cert_sha256"]) & {sig.lower() for sig in expected_signatures}:
                raise ApkError(
                    "Downloaded APK signing certificate does not match the patch source's expected certificate"
                )
    elif expected_signatures:
        warnings.append("apksigner.jar unavailable; signing certificate was not checked")
    return info, warnings, signature_result
