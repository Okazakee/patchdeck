"""Patch metadata normalization, selection, and version resolution.

The official Morphe repositories publish ``patches-list.json`` with structured
metadata. Third-party bundles may only ship an ``.mpp``; for those we parse the
text produced by ``morphe-desktop list-patches`` and use the same normalized
catalog shape.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable

from .util import sha256_bytes, sort_versions, version_key


# ---------------------------------------------------------------------------
# Text output parser (fallback for bundles without patches-list.json)


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"true", "1", "yes", "on"}


def _option_default(raw: str | None, type_name: str):
    if raw is None or raw == "":
        return None
    if raw == "null":
        return None
    if type_name.lower().endswith("boolean"):
        return _as_bool(raw)
    if any(token in type_name.lower() for token in ("int", "long", "short")):
        try:
            return int(raw)
        except ValueError:
            return raw
    return raw


def parse_patch_list_text(text: str) -> list[dict]:
    """Parse ``list-patches --patches X -p -v -o -x`` output into dicts."""
    patches: list[dict] = []
    current: dict | None = None
    section: str | None = None
    option: dict | None = None

    def flush_option():
        nonlocal option
        if current is not None and option is not None:
            current["options"].append(option)
        option = None

    def flush_patch():
        nonlocal current, section, option
        flush_option()
        if current is not None:
            patches.append(current)
        current = None
        section = None

    for raw_line in text.splitlines():
        line = raw_line.rstrip("\n")
        index_match = re.match(r"^(?:INFO: )?Index: (\d+)$", line.strip())
        if index_match:
            flush_patch()
            current = {
                "index": int(index_match.group(1)),
                "name": "",
                "description": "",
                "default": False,
                "options": [],
                "packages": {},
            }
            section = "header"
            continue
        if current is None:
            continue

        stripped = line.strip()
        if line.startswith("Name: "):
            flush_option()
            current["name"] = line[len("Name: "):].strip()
            section = "header"
        elif line.startswith("Description: "):
            current["description"] = line[len("Description: "):].strip()
        elif line.startswith("Enabled: "):
            current["default"] = _as_bool(line[len("Enabled: "):])
        elif line.startswith("Options:"):
            section = "options"
        elif line.startswith("Compatible packages:"):
            flush_option()
            section = "packages"
        elif section == "options" and line.startswith("\tTitle: "):
            flush_option()
            option = {
                "key": "",
                "title": line[len("\tTitle: "):].strip(),
                "description": None,
                "required": False,
                "type": "kotlin.String",
                "default": None,
                "values": None,
            }
            option["_values_list"] = []
        elif section == "options" and option is not None:
            if line.startswith("\tDescription: "):
                option["description"] = line[len("\tDescription: "):].strip()
            elif line.startswith("\tRequired: "):
                option["required"] = _as_bool(line[len("\tRequired: "):])
            elif line.startswith("\tKey: "):
                option["key"] = line[len("\tKey: "):].strip()
            elif line.startswith("\tDefault: "):
                option["default"] = line[len("\tDefault: "):].strip()
            elif line.startswith("\tType: "):
                type_name = line[len("\tType: "):].strip()
                option["type"] = type_name
                option["default"] = _option_default(
                    None if option.get("default") is None else str(option.get("default")), type_name
                )
            elif line.startswith("\tPossible values:"):
                option["values"] = {}
            elif line.startswith("\t\t") and option.get("values") is not None:
                raw = line.strip()
                if raw:
                    match = re.match(r"^(.*?)\s*\((.*)\)$", raw)
                    if match:
                        value, label = match.group(1), match.group(2)
                    else:
                        value = label = raw
                    option["values"][label] = value if value not in {"null", "None"} else None
        elif section == "packages" and line.startswith("\tPackage name: "):
            package = line[len("\tPackage name: "):].strip()
            current["packages"].setdefault(package, {"targets": [], "apk_file_type": None, "form_factor": None})
            current["_current_package"] = package
        elif section == "packages" and line.startswith("\tCompatible versions:"):
            if current.get("_current_package"):
                current["packages"][current["_current_package"]]["targets"] = []
        elif section == "packages" and line.startswith("\t\t") and current.get("_current_package"):
            version = line.strip()
            if version:
                current["packages"][current["_current_package"]]["targets"].append(
                    {"version": version, "version_code": None, "experimental": False, "min_sdk": None}
                )
        elif section == "packages" and line.startswith("\tForm factor: ") and current.get("_current_package"):
            current["packages"][current["_current_package"]]["form_factor"] = line.split(":", 1)[1].strip()

    flush_patch()
    for patch in patches:
        patch.pop("_current_package", None)
        patch["description"] = patch.get("description") or ""
    return [patch for patch in patches if patch.get("name")]


# ---------------------------------------------------------------------------
# Normalization


def _targets(value: Any) -> list[dict]:
    result = []
    for target in value or []:
        if not isinstance(target, dict):
            continue
        version = str(target.get("version") or "").strip()
        if not version:
            continue
        result.append(
            {
                "version": version,
                "version_code": target.get("versionCodes") or target.get("version_code"),
                "experimental": bool(target.get("isExperimental", target.get("experimental", False))),
                "min_sdk": target.get("minSdk", target.get("min_sdk")),
                "description": target.get("description"),
            }
        )
    return result


def _options(value: Any) -> list[dict]:
    result = []
    for item in value or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        values = item.get("values")
        if isinstance(values, list):
            # Defensive: some third-party bundles use a list of {label,value}.
            converted = {}
            for entry in values:
                if isinstance(entry, dict):
                    label = str(entry.get("label") or entry.get("name") or entry.get("value") or "")
                    converted[label] = entry.get("value")
                else:
                    converted[str(entry)] = entry
            values = converted
        if values is not None and not isinstance(values, dict):
            values = None
        result.append(
            {
                "key": key,
                "title": item.get("title") or key,
                "description": item.get("description"),
                "required": bool(item.get("required", False)),
                "type": item.get("type") or "kotlin.String",
                "default": item.get("default"),
                "values": values,
            }
        )
    return result


def _patch_packages_json(patch: dict) -> dict[str, dict]:
    packages: dict[str, dict] = {}
    for entry in patch.get("compatiblePackages") or []:
        if not isinstance(entry, dict):
            continue
        package = str(entry.get("packageName") or "").strip()
        if not package:
            continue
        packages[package] = {
            "name": entry.get("name"),
            "description": entry.get("description"),
            "apk_file_type": entry.get("apkFileType"),
            "form_factor": entry.get("formFactor"),
            "signatures": [str(sig).lower() for sig in (entry.get("signatures") or []) if sig],
            "targets": _targets(entry.get("targets")),
        }
    return packages


def normalize_catalog(
    *,
    bundle_version: str,
    bundle_name: str = "",
    patcher_version: str = "",
    bundle_sha256: str = "",
    bundle_path: str = "",
    release_url: str = "",
    channel: str = "stable",
    json_metadata: dict | None = None,
    parsed_patches: list[dict] | None = None,
    generated_at: str = "",
) -> dict:
    """Merge official JSON metadata with the CLI's text output.

    JSON gives exact experimental flags, option metadata and signing
    certificates. The text output gives the local patch index used by
    ``--ei``/``--di`` and covers bundles that do not publish JSON metadata.
    """
    parsed_patches = parsed_patches or []
    json_patches = (json_metadata or {}).get("patches") or []

    # Index the text output by (name, frozenset(package names)); fall back to
    # name-only matches for odd third-party output.
    by_key: dict[tuple[str, frozenset[str]], list[dict]] = {}
    by_name: dict[str, list[dict]] = {}
    for item in parsed_patches:
        key = (item.get("name", ""), frozenset((item.get("packages") or {}).keys()))
        by_key.setdefault(key, []).append(item)
        by_name.setdefault(item.get("name", ""), []).append(item)
    used: set[int] = set()

    merged: list[dict] = []
    if json_patches:
        for json_patch in json_patches:
            name = str(json_patch.get("name") or "").strip()
            if not name:
                continue
            packages = _patch_packages_json(json_patch)
            key = (name, frozenset(packages.keys()))
            candidates = [p for p in by_key.get(key, []) if p.get("index") not in used]
            if not candidates:
                candidates = [
                    p
                    for p in by_name.get(name, [])
                    if p.get("index") not in used
                    and (
                        (not packages and not (p.get("packages") or {}))
                        or (packages and set(packages).issubset(set((p.get("packages") or {}).keys())))
                    )
                ]
            parsed = candidates[0] if candidates else None
            index = parsed["index"] if parsed else -1
            if parsed:
                used.add(index)
            options = _options(json_patch.get("options"))
            if not options and parsed:
                options = _options(parsed.get("options"))
            merged.append(
                {
                    "index": index,
                    "name": name,
                    "description": json_patch.get("description") or (parsed or {}).get("description") or "",
                    "default": bool(json_patch.get("default", (parsed or {}).get("default", False))),
                    "packages": packages,
                    "options": options,
                }
            )
        # Keep text-only patches (third-party oddities) at the end.
        for parsed in parsed_patches:
            if parsed.get("index") in used:
                continue
            merged.append(
                {
                    "index": parsed.get("index", -1),
                    "name": parsed.get("name", ""),
                    "description": parsed.get("description", ""),
                    "default": bool(parsed.get("default", False)),
                    "packages": parsed.get("packages") or {},
                    "options": _options(parsed.get("options")),
                }
            )
    else:
        for parsed in parsed_patches:
            merged.append(
                {
                    "index": parsed.get("index", -1),
                    "name": parsed.get("name", ""),
                    "description": parsed.get("description", ""),
                    "default": bool(parsed.get("default", False)),
                    "packages": parsed.get("packages") or {},
                    "options": _options(parsed.get("options")),
                }
            )

    packages: dict[str, dict] = {}
    for patch in merged:
        for package, info in patch.get("packages", {}).items():
            target = packages.setdefault(
                package,
                {
                    "name": info.get("name") or package,
                    "apk_file_type": info.get("apk_file_type"),
                    "form_factor": info.get("form_factor"),
                    "signatures": [],
                    "targets": [],
                },
            )
            if not target.get("name") or target["name"] == package:
                target["name"] = info.get("name") or target.get("name") or package
            for field, value in (
                ("apk_file_type", info.get("apk_file_type")),
                ("form_factor", info.get("form_factor")),
            ):
                if value and not target.get(field):
                    target[field] = value
            for signature in info.get("signatures") or []:
                if signature not in target["signatures"]:
                    target["signatures"].append(signature)
            known = {target_version["version"] for target_version in target["targets"]}
            for target_version in info.get("targets") or []:
                if target_version["version"] not in known:
                    target["targets"].append(target_version)
                    known.add(target_version["version"])

    return {
        "schema": 1,
        "bundle_version": bundle_version,
        "bundle_name": bundle_name,
        "patcher_version": patcher_version,
        "bundle_sha256": bundle_sha256,
        "bundle_path": bundle_path,
        "release_url": release_url,
        "channel": channel,
        "generated_at": generated_at,
        "patch_count": len(merged),
        "patches": merged,
        "packages": packages,
    }


# ---------------------------------------------------------------------------
# Selection


def patch_scope(patch: dict) -> str:
    return "universal" if not patch.get("packages") else "package"


def eligible_patches(catalog: dict, package: str) -> list[dict]:
    result = []
    for patch in catalog.get("patches") or []:
        packages = patch.get("packages") or {}
        if not packages or package in packages:
            result.append(patch)
    return result


def _selection_keys(patches: list[dict]) -> dict[int, str]:
    counts: dict[str, int] = {}
    for patch in patches:
        counts[patch["name"]] = counts.get(patch["name"], 0) + 1
    keys = {}
    for patch in patches:
        name = patch["name"]
        if counts.get(name, 0) <= 1:
            keys[id(patch)] = name
        else:
            scope = patch_scope(patch)
            if patch.get("index", -1) >= 0:
                keys[id(patch)] = f"{name} [{scope} #{patch['index']}]"
            else:
                keys[id(patch)] = f"{name} [{scope}]"
    return keys


selection_keys = _selection_keys


def _preferred_name_group(patches: list[dict], package: str) -> dict | None:
    """Pick one patch when several share a name (package-specific beats universal)."""
    specific = [p for p in patches if package in (p.get("packages") or {})]
    if specific:
        return specific[0]
    return patches[0] if patches else None


def _default_options(patch: dict) -> dict:
    return {option["key"]: option.get("default") for option in patch.get("options") or []}


def default_selection(catalog: dict, package: str, allow_experimental: bool = False) -> dict:
    patches = eligible_patches(catalog, package)
    keys = _selection_keys(patches)
    groups: dict[str, list[dict]] = {}
    for patch in patches:
        groups.setdefault(patch["name"], []).append(patch)

    selected = []
    disabled = []
    warnings = []
    for name, group in groups.items():
        preferred = _preferred_name_group([p for p in group if p.get("default")], package)
        if preferred is None:
            disabled.extend(group)
            continue
        if not allow_experimental and _only_experimental(preferred, package):
            warnings.append(f"Patch '{name}' only targets experimental app versions; skipped")
            disabled.extend(group)
            continue
        selected.append(
            {
                "key": keys[id(preferred)],
                "patch": preferred,
                "enabled": True,
                "options": _default_options(preferred),
            }
        )
        disabled.extend(p for p in group if p is not preferred)
    return {"selected": selected, "disabled": disabled, "warnings": warnings, "missing": []}


def _only_experimental(patch: dict, package: str) -> bool:
    info = (patch.get("packages") or {}).get(package)
    if not info:
        return False
    targets = info.get("targets") or []
    if not targets:
        return False
    return all(target.get("experimental") for target in targets)


def _find_stored(stored: dict, key: str, name: str, scope: str) -> tuple[str, dict] | None:
    if key in stored:
        return key, stored[key]
    # Backward/forward compatibility when duplicate keys appear or disappear.
    if name in stored:
        return name, stored[name]
    pattern = re.compile(rf"^{re.escape(name)} \[{re.escape(scope)}(?: #\d+)?\]$")
    for candidate_key, value in stored.items():
        if pattern.match(candidate_key):
            return candidate_key, value
    return None


def custom_selection(
    catalog: dict,
    package: str,
    stored: dict | None,
    allow_experimental: bool = False,
) -> dict:
    patches = eligible_patches(catalog, package)
    keys = _selection_keys(patches)
    stored_map = (stored or {}).get("patches") if isinstance(stored, dict) else None
    stored_map = stored_map if isinstance(stored_map, dict) else {}

    groups: dict[str, list[dict]] = {}
    for patch in patches:
        groups.setdefault(patch["name"], []).append(patch)

    selected = []
    disabled = []
    missing = []
    warnings = []
    matched_keys: set[str] = set()

    for name, group in groups.items():
        candidates = []
        for patch in group:
            key = keys[id(patch)]
            found = _find_stored(stored_map, key, name, patch_scope(patch))
            if found:
                matched_keys.add(found[0])
                candidates.append((patch, key, found[1]))
        enabled_candidates = [(p, k, v) for p, k, v in candidates if v.get("enabled", False)]
        if enabled_candidates:
            chosen = _preferred_name_group([p for p, _, _ in enabled_candidates], package)
            if len(enabled_candidates) > 1:
                warnings.append(f"Multiple variants of '{name}' were enabled; using one")
            entry = next(item for item in enabled_candidates if item[0] is chosen)
            patch, key, value = entry
            if not allow_experimental and _only_experimental(patch, package):
                missing.append(f"Patch '{name}' has no stable target versions")
                disabled.extend(group)
                continue
            options = _default_options(patch)
            if isinstance(value.get("options"), dict):
                options.update(value["options"])
            selected.append(
                {
                    "key": key,
                    "patch": patch,
                    "enabled": True,
                    "options": options,
                }
            )
            disabled.extend(p for p in group if p is not patch)
        else:
            # New patches follow their upstream default; explicit disabled stays disabled.
            preferred = _preferred_name_group([p for p in group if p.get("default")], package)
            if preferred is not None and not any(
                _find_stored(stored_map, keys[id(p)], name, patch_scope(p)) for p in group
            ):
                if not allow_experimental and _only_experimental(preferred, package):
                    disabled.extend(group)
                    continue
                selected.append(
                    {
                        "key": keys[id(preferred)],
                        "patch": preferred,
                        "enabled": True,
                        "options": _default_options(preferred),
                    }
                )
                disabled.extend(p for p in group if p is not preferred)
                warnings.append(f"New patch '{name}' enabled with its default state")
            else:
                disabled.extend(group)

    for key in stored_map:
        if key not in matched_keys:
            missing.append(key)

    return {
        "selected": selected,
        "disabled": disabled,
        "warnings": warnings,
        "missing": missing,
    }


def validate_options(patch: dict, values: dict) -> tuple[dict, list[str]]:
    errors = []
    result = {}
    for option in patch.get("options") or []:
        key = option["key"]
        value = values.get(key, option.get("default"))
        type_name = (option.get("type") or "").lower()
        if value is not None:
            if "boolean" in type_name and not isinstance(value, bool):
                if isinstance(value, str) and value.lower() in {"true", "false"}:
                    value = value.lower() == "true"
                else:
                    errors.append(f"{patch['name']}: option '{key}' must be a boolean")
            elif any(token in type_name for token in ("int", "long", "short")):
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    errors.append(f"{patch['name']}: option '{key}' must be an integer")
            elif "string" in type_name and not isinstance(value, str):
                value = str(value)
        if option.get("required") and (value is None or value == ""):
            errors.append(f"{patch['name']}: option '{key}' is required")
        allowed_values = option.get("values")
        if allowed_values and value not in allowed_values.values():
            errors.append(f"{patch['name']}: option '{key}' has an unsupported value")
        result[key] = value
    return result, errors


def allowed_versions(selected: list[dict], package: str, allow_experimental: bool = False) -> tuple[list[str], list[dict]]:
    constraints = []
    for entry in selected:
        patch = entry["patch"]
        info = (patch.get("packages") or {}).get(package)
        if not info:
            continue
        targets = info.get("targets") or []
        if not targets:
            continue
        versions = {
            target["version"]
            for target in targets
            if allow_experimental or not target.get("experimental")
        }
        constraints.append({"name": patch["name"], "versions": versions})
    if not constraints:
        return [], constraints
    intersection = set(constraints[0]["versions"])
    for constraint in constraints[1:]:
        intersection &= constraint["versions"]
    return sort_versions(intersection), constraints


def version_conflicts(selected: list[dict], package: str, allow_experimental: bool = False) -> list[str]:
    _, constraints = allowed_versions(selected, package, allow_experimental)
    if not constraints:
        return []
    intersection = set(constraints[0]["versions"])
    for constraint in constraints[1:]:
        intersection &= constraint["versions"]
    if intersection:
        return []
    messages = []
    for constraint in constraints:
        if not constraint["versions"]:
            messages.append(f"Patch '{constraint['name']}' has no target version for {package}")
    if not messages:
        newest = []
        for constraint in constraints:
            newest.append((constraint["name"], sort_versions(constraint["versions"])[:4]))
        messages.append("Selected patches do not share a compatible version: " + ", ".join(
            f"{name} -> {', '.join(versions)}" for name, versions in newest
        ))
    return messages


def build_fingerprint(
    *,
    package: str,
    app_version: str,
    arch: str,
    mode: str,
    sources: list[dict],
    selected: list[dict],
    cli_version: str,
    cert_sha256: str,
) -> str:
    canonical = {
        "schema": 1,
        "package": package,
        "app_version": app_version,
        "arch": arch,
        "mode": mode,
        "split_support": 1,
        "cli_version": cli_version,
        "cert_sha256": cert_sha256,
        "sources": sorted(
            [
                {
                    "id": source.get("source_id"),
                    "sha256": source.get("bundle_sha256"),
                    "version": source.get("bundle_version"),
                }
                for source in sources
            ],
            key=lambda item: (item["id"] is None, item["id"] or 0),
        ),
        "patches": sorted(
            [
                {
                    "source_id": entry.get("source_id"),
                    "name": entry["patch"]["name"],
                    "options": entry.get("options") or {},
                }
                for entry in selected
            ],
            key=lambda item: (item["source_id"] or 0, item["name"], json.dumps(item["options"], sort_keys=True)),
        ),
    }
    return sha256_bytes(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def catalog_packages(catalog: dict) -> list[dict]:
    packages = []
    for package, info in sorted((catalog.get("packages") or {}).items()):
        versions = sort_versions({target["version"] for target in info.get("targets") or []})
        packages.append(
            {
                "package": package,
                "name": info.get("name") or package,
                "patch_count": sum(
                    1
                    for patch in catalog.get("patches") or []
                    if package in (patch.get("packages") or {}) or not patch.get("packages")
                ),
                "versions": versions,
                "apk_file_type": info.get("apk_file_type"),
            }
        )
    return packages
