"""Build pipeline: resolve, download, patch, sign, verify, store, deliver."""
from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from .apk import ApkError, ApkInfo, extract_base_apk, inspect_apk, validate_source_apk, verify_apk_signature
from .config import Config
from .db import Database
from .metadata import (
    allowed_versions,
    build_fingerprint,
    custom_selection,
    default_selection,
    validate_options,
    version_conflicts,
)
from .patcher import CliError, MorpheCli
from .providers import Candidate, ProviderError, ProviderManager, parse_arch_prefs
from .signing import KeystoreInfo, ensure_keystore
from .sources import SourceError, SourceManager
from .split import requires_splits, sign_apk, universalize_apk
from .telegram import DeliveryError, TelegramClient
from .util import (
    atomic_json,
    ensure_under,
    iso,
    parse_iso,
    remove_tree,
    safe_filename,
    sha256_file,
    utc_now,
    version_key,
)


class PipelineError(RuntimeError):
    pass


@dataclass
class Plan:
    sources: list[dict]
    selected: list[dict]
    disabled: list[dict]
    warnings: list[str]
    allowed_versions: list[str]
    candidates: list[Candidate]
    app_version: str
    arch_prefs: list[str]
    arch_label: str
    apk_file_type: str | None
    app_name: str
    signatures: list[str]
    fingerprint: str
    bundle_version: str
    source_label: str
    package: str = ""
    manual_url: str = ""

    def to_dict(self) -> dict:
        return {
            "sources": [
                {
                    "id": source["id"],
                    "name": source["name"],
                    "bundle_version": source["bundle_version"],
                    "bundle_sha256": source["bundle_sha256"],
                }
                for source in self.sources
            ],
            "app_version": self.app_version,
            "allowed_versions": self.allowed_versions,
            "patch_count": len(self.selected),
            "arch": self.arch_label,
            "fingerprint": self.fingerprint,
            "bundle_version": self.bundle_version,
            "warnings": self.warnings,
            "candidates": [candidate.to_dict() for candidate in self.candidates[:10]],
        }


class Pipeline:
    def __init__(
        self,
        cfg: Config,
        db: Database,
        sources: SourceManager,
        providers: ProviderManager,
        cli: MorpheCli,
        telegram: TelegramClient,
    ):
        self.cfg = cfg
        self.db = db
        self.sources = sources
        self.providers = providers
        self.cli = cli
        self.telegram = telegram
        try:
            self.keystore: KeystoreInfo = ensure_keystore(cfg)
        except Exception:
            # The service must still start so the UI can explain the problem.
            self.keystore = None  # type: ignore[assignment]
        self.cli_version = ""
        try:
            self.cli_version = self.cli.version()
        except CliError:
            self.cli_version = "unknown"

    # -- resolution ------------------------------------------------------
    def _source_rows(self, profile: dict) -> list[dict]:
        ids = self.db.loads(profile.get("source_ids"), []) or []
        rows = self.db.query("SELECT * FROM sources ORDER BY id")
        if ids:
            wanted = {int(value) for value in ids if str(value).isdigit()}
            rows = [row for row in rows if row["id"] in wanted]
        else:
            rows = [row for row in rows if row["enabled"]]
        return rows

    def _load_sources(self, profile: dict, log) -> list[dict]:
        rows = self._source_rows(profile)
        if not rows:
            raise PipelineError("No patch source is selected for this profile")
        result = []
        errors = []
        for row in rows:
            if not row["enabled"]:
                continue
            if not row["trusted"]:
                errors.append(f"Source '{row['name']}' is not trusted; enable trust explicitly before patching")
                continue
            try:
                variant = self.sources.ensure(
                    row["id"],
                    channel=profile.get("channel") or row["channel"],
                    pin=row.get("pinned_version"),
                )
            except SourceError as exc:
                errors.append(f"Source '{row['name']}' could not be refreshed: {exc}")
                continue
            catalog = variant.get("metadata")
            if not catalog:
                errors.append(f"Source '{row['name']}' has no metadata yet")
                continue
            package = profile["package"]
            if package not in (catalog.get("packages") or {}):
                if not any(not patch.get("packages") for patch in catalog.get("patches") or []):
                    errors.append(f"Source '{row['name']}' does not support {package}")
                    continue
            bundle_path = Path(variant.get("bundle_path") or "")
            if not bundle_path.exists():
                errors.append(f"Source '{row['name']}' bundle is missing at {bundle_path}")
                continue
            if variant.get("stale_error"):
                log(f"Warning: using cached metadata for {row['name']}: {variant['stale_error']}")
            result.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "bundle_path": str(bundle_path),
                    "bundle_version": variant.get("bundle_version") or "unknown",
                    "bundle_name": variant.get("bundle_name") or row["name"],
                    "bundle_sha256": variant.get("bundle_sha256") or "",
                    "patcher_version": variant.get("patcher_version") or "",
                    "catalog": catalog,
                    "stale_error": variant.get("stale_error"),
                }
            )
        if not result:
            raise PipelineError("; ".join(errors) or "No usable patch source")
        if errors:
            log("Source warnings: " + "; ".join(errors))
        return result

    def _select_patches(self, profile: dict, sources: list[dict], log) -> tuple[list[dict], list[dict], list[str]]:
        package = profile["package"]
        mode = (profile.get("patch_mode") or "default").lower()
        stored = self.db.loads(profile.get("patch_selection"), {}) or {}
        stored_patches = stored.get("patches") if isinstance(stored, dict) else {}
        stored_patches = stored_patches if isinstance(stored_patches, dict) else {}
        selected: list[dict] = []
        disabled: list[dict] = []
        warnings: list[str] = []
        missing: list[str] = []
        allow_experimental = bool(profile.get("allow_experimental"))

        for source in sources:
            catalog = source["catalog"]
            if mode == "custom":
                prefix = f"{source['id']}|"
                sub = {
                    key[len(prefix):]: value
                    for key, value in stored_patches.items()
                    if key.startswith(prefix)
                }
                if not sub and len(sources) == 1:
                    sub = stored_patches
                result = custom_selection(catalog, package, {"patches": sub}, allow_experimental)
                missing.extend(f"{source['name']}: {key}" for key in result.get("missing") or [])
            else:
                result = default_selection(catalog, package, allow_experimental)
            warnings.extend(f"{source['name']}: {value}" for value in result.get("warnings") or [])
            for kind, target in (("selected", selected), ("disabled", disabled)):
                for entry in result.get(kind) or []:
                    entry = dict(entry)
                    entry["source_id"] = source["id"]
                    entry["source_name"] = source["name"]
                    entry["bundle_version"] = source["bundle_version"]
                    target.append(entry)
            for key in result.get("missing") or []:
                missing.append(f"{source['name']}: {key}")

        if missing:
            raise PipelineError(
                "Patch selection references patches that no longer exist: "
                + ", ".join(sorted(set(missing)))
                + ". Review the profile's custom patch selection."
            )
        if not selected:
            raise PipelineError("No patches are selected for this profile")

        # Duplicate names across sources are dangerous: the options file is
        # keyed by patch name and the patcher cannot distinguish them.
        seen: dict[str, str] = {}
        for entry in selected:
            name = entry["patch"]["name"]
            if name in seen and seen[name] != str(entry["source_id"]):
                raise PipelineError(
                    f"Patch '{name}' is selected from multiple sources ({seen[name]} and {entry['source_id']}); "
                    "select one source per patch name"
                )
            seen[name] = str(entry["source_id"])

        for entry in selected:
            options, errors = validate_options(entry["patch"], entry.get("options") or {})
            if errors:
                raise PipelineError("; ".join(errors))
            entry["options"] = options
        log(f"Selected {len(selected)} patch(es) from {len(sources)} source(s)")
        return selected, disabled, warnings

    def _package_info(self, sources: list[dict], package: str) -> tuple[str, list[str], str | None]:
        name = package
        signatures: list[str] = []
        file_types: list[str] = []
        for source in sources:
            info = (source["catalog"].get("packages") or {}).get(package)
            if not info:
                continue
            name = info.get("name") or name
            for signature in info.get("signatures") or []:
                if signature not in signatures:
                    signatures.append(signature)
            if info.get("apk_file_type"):
                file_types.append(str(info["apk_file_type"]).upper())
        if not file_types:
            file_type = None
        elif "APK_REQUIRED" in file_types:
            file_type = "APK_REQUIRED"
        elif "APKM" in file_types:
            file_type = "APKM"
        else:
            file_type = file_types[0]
        return name, signatures, file_type

    def resolve_plan(self, profile: dict, log, *, allow_no_candidate: bool = False) -> Plan:
        sources = self._load_sources(profile, log)
        selected, disabled, warnings = self._select_patches(profile, sources, log)
        package = profile["package"]
        allow_experimental = bool(profile.get("allow_experimental"))
        conflicts = version_conflicts(selected, package, allow_experimental)
        if conflicts:
            raise PipelineError("; ".join(conflicts))
        versions, constraints = allowed_versions(selected, package, allow_experimental)
        pinned = (profile.get("pinned_version") or "").strip()
        if pinned:
            if versions and pinned not in versions:
                raise PipelineError(
                    f"Pinned app version {pinned} is not supported by the selected patches; "
                    f"supported: {', '.join(versions[:12])}"
                )
            versions = [pinned]
        app_name, signatures, file_type = self._package_info(sources, package)
        arch_prefs = parse_arch_prefs(profile.get("arch") or "arm64-v8a")
        arch_label = profile.get("arch") or "arm64-v8a"

        manual_url = (profile.get("manual_apk_url") or "").strip()
        candidates: list[Candidate] = []
        if not manual_url and not allow_no_candidate:
            try:
                candidates = self.providers.find(
                    package=package,
                    versions=versions or None,
                    arch_prefs=arch_prefs,
                    apk_file_type=file_type,
                    app_name=app_name,
                    provider_order=profile.get("provider_order"),
                    log=log,
                )
            except ProviderError as exc:
                if not pinned:
                    raise PipelineError(f"No APK provider could satisfy the request: {exc}") from exc
                candidates = []
        if pinned:
            candidates = [candidate for candidate in candidates if candidate.version == pinned]
        if not candidates and not manual_url and not allow_no_candidate:
            raise PipelineError(
                "No downloadable APK was found for the compatible version(s): "
                + (", ".join(versions[:12]) if versions else "any version")
            )

        planned_version = pinned or (candidates[0].version if candidates else "unknown")
        bundle_version = ", ".join(
            f"{source['bundle_name']} v{source['bundle_version']}" for source in sources
        )
        fingerprint = build_fingerprint(
            package=package,
            app_version=planned_version,
            arch=arch_label,
            mode="custom" if (profile.get("patch_mode") or "default") == "custom" else "default",
            sources=sources,
            selected=selected,
            cli_version=self.cli_version,
            cert_sha256=self.keystore.sha256 if self.keystore else "",
        )
        return Plan(
            sources=sources,
            selected=selected,
            disabled=disabled,
            warnings=warnings,
            allowed_versions=versions,
            candidates=candidates,
            app_version=planned_version,
            arch_prefs=arch_prefs,
            arch_label=arch_label,
            apk_file_type=file_type,
            app_name=app_name,
            signatures=signatures,
            fingerprint=fingerprint,
            bundle_version=bundle_version,
            source_label=bundle_version,
            package=package,
            manual_url=manual_url,
        )

    # -- files -----------------------------------------------------------
    def _options_file(self, path: Path, plan: Plan) -> None:
        data = []
        for source in plan.sources:
            patches = {}
            for entry in plan.selected:
                if entry.get("source_id") != source["id"]:
                    continue
                patches[entry["patch"]["name"]] = {
                    "enabled": True,
                    "options": entry.get("options") or {},
                }
            data.append(
                {
                    "meta": {
                        "created_at": iso(),
                        "source": Path(source["bundle_path"]).name,
                        "sha256": source["bundle_sha256"],
                    },
                    "patches": patches,
                }
            )
        atomic_json(path, data, 0o600)

    def _artifact_filename(self, profile: dict, plan: Plan, version: str, job_id: int) -> str:
        name = safe_filename(
            f"{profile['name']}_{version}_{plan.bundle_version}_{plan.arch_label}_job{job_id}.apk",
            "patched.apk",
        )
        if not name.endswith(".apk"):
            name += ".apk"
        return name

    def _download_candidate(self, candidate: Candidate, workdir: Path, plan: Plan, log) -> tuple[Path, ApkInfo] | None:
        suffix = ".apk"
        if candidate.kind == "bundle":
            suffix = ".apkm" if candidate.filename.lower().endswith(".apkm") else ".xapk"
        elif candidate.filename.lower().endswith(".apk"):
            suffix = ".apk"
        dest = workdir / f"input{suffix}"
        try:
            path = self.providers.download(candidate, dest, log)
            info, warnings, signature = validate_source_apk(
                path,
                expected_package=plan.package,
                expected_version=candidate.version,
                expected_abis=plan.arch_prefs,
                expected_signatures=plan.signatures,
                apk_file_type=plan.apk_file_type,
                java=self.cfg.java,
                apksigner_jar=self.cfg.apksigner_jar,
            )
            for warning in warnings:
                log(f"Warning: {warning}")
            return path, info
        except Exception as exc:
            log(f"Candidate {candidate.provider}/{candidate.filename} rejected: {exc}")
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            return None

    def _download_manual_url(self, plan: Plan, workdir: Path, log) -> tuple[Path, ApkInfo] | None:
        from .util import download_file

        url = plan.manual_url
        suffix = ".apk"
        lower = url.lower()
        for candidate_suffix in (".apkm", ".xapk", ".apks", ".apk"):
            if lower.split("?")[0].endswith(candidate_suffix):
                suffix = candidate_suffix
                break
        dest = workdir / f"input{suffix}"
        try:
            download_file(
                url,
                dest,
                timeout=600,
                max_bytes=self.db.get_int("max_download_mb", 500) * 1024 * 1024,
                allow_private=self.db.get_bool("allow_private_urls", False),
            )
            info, warnings, _ = validate_source_apk(
                dest,
                expected_package=plan.package,
                expected_version=None,
                expected_abis=plan.arch_prefs,
                expected_signatures=plan.signatures,
                apk_file_type=plan.apk_file_type,
                java=self.cfg.java,
                apksigner_jar=self.cfg.apksigner_jar,
            )
            for warning in warnings:
                log(f"Warning: {warning}")
            return dest, info
        except Exception as exc:
            log(f"Manual APK URL rejected: {exc}")
            return None

    def _upload_file(self, upload_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", upload_id or ""):
            raise PipelineError("Invalid upload id")
        path = ensure_under(self.cfg.uploads_dir / upload_id, self.cfg.uploads_dir)
        if not path.exists():
            raise PipelineError("Uploaded APK was not found")
        return path

    def _base_from_bundle(self, bundle_path: Path, workdir: Path, log) -> tuple[Path, ApkInfo]:
        base_path = workdir / "base.apk"
        try:
            extract_base_apk(bundle_path, base_path)
            base_info = inspect_apk(base_path)
        except (ApkError, OSError) as exc:
            raise PipelineError(f"Could not extract the base APK from the split bundle: {exc}") from exc
        log(f"Split bundle: using base {base_path.name} ({base_info.version_name}, ABIs: {', '.join(base_info.abis) or 'none'})")
        return base_path, base_info

    def _merge_bundle_universal(self, bundle_path: Path, workdir: Path, log) -> tuple[Path, ApkInfo] | None:
        """Merge XAPK/APKM splits into a stock universal APK with APKEditor."""
        if not Path(self.cfg.apkeditor_jar).exists():
            log("APKEditor is not available; falling back to base+ABI split handling")
            return None
        raw = workdir / "input-universal-unsigned.apk"
        signed = workdir / "input-universal.apk"
        try:
            proc = subprocess.run(
                [
                    self.cfg.java,
                    "-jar",
                    self.cfg.apkeditor_jar,
                    "m",
                    "-i",
                    str(bundle_path),
                    "-o",
                    str(raw),
                    "-clean-meta",
                ],
                capture_output=True,
                text=True,
                timeout=self.db.get_int("build_timeout_seconds", 3600),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            log(f"APKEditor merge failed: {exc}")
            return None
        if proc.returncode != 0 or not raw.exists():
            log(f"APKEditor merge failed: {(proc.stderr or proc.stdout or '').strip()[-800:]}")
            return None
        try:
            info = inspect_apk(raw)
            if info.kind != "apk":
                raise ApkError("APKEditor output is not a standalone APK")
            if requires_splits(info):
                raise ApkError("APKEditor output still declares split requirements")
            sign_apk(
                java=self.cfg.java,
                apksigner_jar=self.cfg.apksigner_jar,
                keystore_path=self.keystore.path,
                keystore_password=self.keystore.password,
                keystore_alias=self.keystore.alias,
                input_apk=raw,
                output_apk=signed,
            )
            signed_info = inspect_apk(signed)
        except Exception as exc:
            log(f"APKEditor output rejected: {exc}")
            raw.unlink(missing_ok=True)
            signed.unlink(missing_ok=True)
            return None
        finally:
            raw.unlink(missing_ok=True)
        log(f"Split bundle merged into universal APK ({signed.stat().st_size} bytes)")
        return signed, signed_info

    def _find_split_bundle(
        self,
        profile: dict,
        plan: Plan,
        version: str,
        workdir: Path,
        log,
    ) -> Path | None:
        """Find an XAPK/APKM for a standalone split base and return its path."""
        try:
            candidates = self.providers.find(
                package=plan.package,
                versions={version},
                arch_prefs=plan.arch_prefs,
                apk_file_type="APKM",
                app_name=plan.app_name,
                provider_order=profile.get("provider_order"),
                log=log,
            )
        except ProviderError as exc:
            log(f"Split bundle lookup failed: {exc}")
            return None
        for candidate in candidates:
            if candidate.kind != "bundle" or candidate.version != version:
                continue
            downloaded = self._download_candidate(candidate, workdir, plan, log)
            if downloaded:
                path, info = downloaded
                if info.kind == "bundle":
                    return path
        return None

    # -- jobs ------------------------------------------------------------
    def check(self, profile: dict, log) -> dict:
        plan = self.resolve_plan(profile, log)
        update_available = plan.fingerprint != (profile.get("last_fingerprint") or "")
        result = {
            "update_available": update_available,
            "app_version": plan.app_version,
            "bundle_version": plan.bundle_version,
            "fingerprint": plan.fingerprint,
            "last_fingerprint": profile.get("last_fingerprint"),
            "patch_count": len(plan.selected),
            "sources": plan.to_dict()["sources"],
            "warnings": plan.warnings,
        }
        if not update_available:
            result["reason"] = "No relevant change since the last successful build"
        log(
            f"Check complete: {'update available' if update_available else 'up to date'} "
            f"(app {plan.app_version}, {len(plan.selected)} patches)"
        )
        return result

    def build(self, profile: dict, job: dict, log, *, force: bool = False, upload_id: str | None = None) -> dict:
        started = time.time()
        if not profile.get("enabled"):
            raise PipelineError("Profile is disabled")
        if not self.keystore:
            raise PipelineError("Signing keystore is not available")
        if not Path(self.cfg.cli_jar).exists():
            raise PipelineError(f"Morphe CLI jar not found at {self.cfg.cli_jar}")
        workdir = self.cfg.tmp_dir / f"job-{job['id']}"
        remove_tree(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        try:
            # Fast duplicate check before provider discovery. The fingerprint
            # can be computed from the last successful app version when no
            # newer supported version exists; this avoids a network round-trip
            # just to discover that nothing changed.
            if not force and not upload_id and not (profile.get("manual_apk_url") or "").strip():
                try:
                    if profile.get("last_fingerprint") and profile.get("last_app_version"):
                        sources = self._load_sources(profile, log)
                        selected, _, _ = self._select_patches(profile, sources, log)
                        versions, _ = allowed_versions(
                            selected, profile["package"], bool(profile.get("allow_experimental"))
                        )
                        if versions and profile["last_app_version"] in versions and versions[0] == profile["last_app_version"]:
                            pre_fp = build_fingerprint(
                                package=profile["package"],
                                app_version=profile["last_app_version"],
                                arch=profile.get("arch") or "arm64-v8a",
                                mode="custom" if (profile.get("patch_mode") or "default") == "custom" else "default",
                                sources=sources,
                                selected=selected,
                                cli_version=self.cli_version,
                                cert_sha256=self.keystore.sha256,
                            )
                            if pre_fp == profile["last_fingerprint"]:
                                log("Precheck: no relevant change; skipping before provider discovery")
                                return {
                                    "skipped": True,
                                    "reason": "No relevant change since the last successful build",
                                    "fingerprint": pre_fp,
                                    "app_version": profile["last_app_version"],
                                    "bundle_version": profile.get("last_bundle_version") or "",
                                    "patch_count": len(selected),
                                }
                except Exception as exc:
                    log(f"Precheck skipped: {exc}")
            log("Resolving patch sources and compatible versions...")
            plan = self.resolve_plan(profile, log, allow_no_candidate=bool(upload_id))
            previous_version = profile.get("last_app_version")
            input_path: Path | None = None
            input_for_cli: Path | None = None
            bundle_path: Path | None = None
            info: ApkInfo | None = None

            if upload_id:
                input_path = self._upload_file(upload_id)
                info, warnings, _ = validate_source_apk(
                    input_path,
                    expected_package=profile["package"],
                    expected_version=None,
                    expected_abis=plan.arch_prefs,
                    expected_signatures=plan.signatures,
                    apk_file_type=plan.apk_file_type,
                    java=self.cfg.java,
                    apksigner_jar=self.cfg.apksigner_jar,
                )
                for warning in warnings:
                    log(f"Warning: {warning}")
                force = True
            elif plan.manual_url:
                downloaded = self._download_manual_url(plan, workdir, log)
                if not downloaded:
                    raise PipelineError("The configured manual APK URL could not be downloaded or validated")
                input_path, info = downloaded
                force = True
            else:
                # If nothing relevant changed, skip before downloading a large APK.
                if plan.fingerprint == (profile.get("last_fingerprint") or "") and not force:
                    log("Build fingerprint is unchanged; skipping download and build")
                    return {
                        "skipped": True,
                        "reason": "No relevant change since the last successful build",
                        "fingerprint": plan.fingerprint,
                        "app_version": plan.app_version,
                        "bundle_version": plan.bundle_version,
                        "patch_count": len(plan.selected),
                    }
                for candidate in plan.candidates:
                    downloaded = self._download_candidate(candidate, workdir, plan, log)
                    if downloaded:
                        input_path, info = downloaded
                        break
                if not input_path or not info:
                    raise PipelineError("All APK candidates failed validation; see the log for details")

            if info is None or input_path is None:
                raise PipelineError("No input APK is available")

            # Split bundles (XAPK/APKM) contain a base APK plus config splits.
            # Patch the base, but keep the bundle so its ABI libraries can be
            # merged into a standalone universal APK after patching.
            if info.kind == "bundle":
                bundle_path = input_path
                merged = self._merge_bundle_universal(bundle_path, workdir, log)
                if merged:
                    input_for_cli, info = merged
                    bundle_path = None
                else:
                    input_for_cli, info = self._base_from_bundle(bundle_path, workdir, log)
            elif requires_splits(info):
                if upload_id or plan.manual_url:
                    raise PipelineError(
                        "The supplied APK is a split base (requiredSplitTypes) without its split files. "
                        "Upload an XAPK/APKM bundle or use a provider that offers one."
                    )
                bundle_path = self._find_split_bundle(profile, plan, info.version_name, workdir, log)
                if not bundle_path:
                    raise PipelineError(
                        f"Split base {info.version_name} requires split files, but no XAPK/APKM "
                        "for this version could be downloaded"
                    )
                merged = self._merge_bundle_universal(bundle_path, workdir, log)
                if merged:
                    input_for_cli, info = merged
                    bundle_path = None
                else:
                    input_for_cli, info = self._base_from_bundle(bundle_path, workdir, log)
            else:
                input_for_cli = input_path

            if input_for_cli is None:
                raise PipelineError("No input APK is available for patching")
            if plan.allowed_versions and info.version_name not in plan.allowed_versions:
                raise PipelineError(
                    f"Input APK version {info.version_name} is not in the supported set: "
                    f"{', '.join(plan.allowed_versions[:12])}"
                )
            if info.package != profile["package"]:
                raise PipelineError(f"Input APK package is {info.package}, expected {profile['package']}")
            plan.app_version = info.version_name
            plan.fingerprint = build_fingerprint(
                package=profile["package"],
                app_version=info.version_name,
                arch=plan.arch_label,
                mode="custom" if (profile.get("patch_mode") or "default") == "custom" else "default",
                sources=plan.sources,
                selected=plan.selected,
                cli_version=self.cli_version,
                cert_sha256=self.keystore.sha256,
            )
            if plan.fingerprint == (profile.get("last_fingerprint") or "") and not force:
                log("Build fingerprint is unchanged after inspecting the APK; skipping")
                return {
                    "skipped": True,
                    "reason": "No relevant change since the last successful build",
                    "fingerprint": plan.fingerprint,
                    "app_version": info.version_name,
                    "bundle_version": plan.bundle_version,
                    "patch_count": len(plan.selected),
                }

            options_path = workdir / "options.json"
            result_path = workdir / "result.json"
            output_path = workdir / "patched.apk"
            cli_tmp = workdir / "cli-tmp"
            cli_tmp.mkdir(exist_ok=True)
            self._options_file(options_path, plan)

            def progress(line: str):
                if line.startswith("INFO: Applying") or line.startswith("INFO: Applied") or line.startswith("INFO: Signing"):
                    log(line)

            log(f"Patching {info.version_name} ({info.kind}, ABIs: {', '.join(info.abis) or 'none'})")
            run, result = self.cli.patch(
                sources=plan.sources,
                selected=plan.selected,
                disabled=plan.disabled,
                input_apk=input_for_cli,
                output_apk=output_path,
                result_path=result_path,
                options_path=options_path,
                temp_path=cli_tmp,
                archs=plan.arch_prefs,
                keystore_path=self.keystore.path,
                keystore_password=self.keystore.password,
                keystore_alias=self.keystore.alias,
                log_path=job["log_path"],
                timeout=self.db.get_int("build_timeout_seconds", 3600),
                on_line=progress,
            )
            if run.timed_out:
                raise PipelineError(f"Morphe CLI timed out after {run.elapsed_seconds:.0f}s")
            if run.returncode != 0:
                raise PipelineError(f"Morphe CLI failed with exit code {run.returncode}: {run.output_tail[-1500:]}")
            if not result or not result.get("success"):
                failed = (result or {}).get("failedPatches") or []
                raise PipelineError(
                    "Patching failed"
                    + (f" (failed patches: {', '.join(failed)})" if failed else "")
                    + f": {run.output_tail[-1200:]}"
                )
            if not output_path.exists() or output_path.stat().st_size == 0:
                raise PipelineError("Morphe CLI reported success but produced no output APK")
            log(
                f"Patch run finished in {run.elapsed_seconds:.1f}s "
                f"(peak JVM RSS {run.peak_rss_mb:.0f} MB)"
            )

            signature = verify_apk_signature(
                output_path,
                java=self.cfg.java,
                apksigner_jar=self.cfg.apksigner_jar,
            )
            if not signature["verified"]:
                raise PipelineError(f"Patched APK signature verification failed: {signature['error']}")
            if self.keystore.sha256 not in signature["cert_sha256"]:
                raise PipelineError(
                    "Patched APK is not signed with the persistent PatchDeck keystore"
                )

            patched_info = inspect_apk(output_path)
            if requires_splits(patched_info) and not bundle_path:
                raise PipelineError(
                    "Patched APK requires split files but no XAPK/APKM bundle is available; "
                    "refusing to publish an un-installable base APK"
                )
            if bundle_path:
                universal_path = workdir / "patched-universal.apk"
                log("Merging split ABI libraries and removing split requirements (universal APK)...")
                universalize_apk(
                    output_path,
                    bundle_path,
                    universal_path,
                    expected_abis=plan.arch_prefs,
                    java=self.cfg.java,
                    apksigner_jar=self.cfg.apksigner_jar,
                    keystore_path=self.keystore.path,
                    keystore_password=self.keystore.password,
                    keystore_alias=self.keystore.alias,
                )
                os.replace(universal_path, output_path)
                signature = verify_apk_signature(
                    output_path,
                    java=self.cfg.java,
                    apksigner_jar=self.cfg.apksigner_jar,
                )
                if not signature["verified"]:
                    raise PipelineError(f"Universal APK signature verification failed: {signature['error']}")
                if self.keystore.sha256 not in signature["cert_sha256"]:
                    raise PipelineError("Universal APK is not signed with the persistent PatchDeck keystore")
                patched_info = inspect_apk(output_path)
                log(f"Universal APK ready ({output_path.stat().st_size} bytes)")

            out_info = patched_info
            if out_info.version_name and out_info.version_name != info.version_name:
                raise PipelineError(
                    f"Patched APK version changed from {info.version_name} to {out_info.version_name}"
                )
            sha = sha256_file(output_path)
            size = output_path.stat().st_size
            artifacts_dir = self.cfg.artifacts_dir / str(profile["id"])
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            artifact_path = artifacts_dir / self._artifact_filename(profile, plan, info.version_name, job["id"])
            os.replace(output_path, artifact_path)
            created = iso()
            artifact_id = self.db.execute(
                "INSERT INTO artifacts(profile_id,job_id,filename,path,size,sha256,package,app_version,"
                "bundle_version,arch,cert_sha256,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    profile["id"],
                    job["id"],
                    artifact_path.name,
                    str(artifact_path),
                    size,
                    sha,
                    out_info.package or info.package,
                    info.version_name,
                    plan.bundle_version,
                    plan.arch_label,
                    self.keystore.sha256,
                    created,
                ),
            )
            self.db.execute(
                "UPDATE profiles SET last_fingerprint=?, last_build_at=?, last_app_version=?, "
                "last_bundle_version=?, last_artifact_id=?, updated_at=? WHERE id=?",
                (
                    plan.fingerprint,
                    created,
                    info.version_name,
                    plan.bundle_version,
                    artifact_id,
                    created,
                    profile["id"],
                ),
            )
            log(f"Artifact stored: {artifact_path.name} ({size} bytes, sha256 {sha[:16]}...)")
            artifact = {
                "id": artifact_id,
                "profile_id": profile["id"],
                "filename": artifact_path.name,
                "path": str(artifact_path),
                "size": size,
                "sha256": sha,
                "app_version": info.version_name,
                "bundle_version": plan.bundle_version,
                "arch": plan.arch_label,
                "cert_sha256": self.keystore.sha256,
                "created_at": created,
                "package": out_info.package or info.package,
            }
            deliveries = self.deliver(artifact, profile, log, previous_version=previous_version)
            self.prune(profile, log)
            elapsed = round(time.time() - started, 1)
            log(f"Build complete in {elapsed:.1f}s")
            return {
                "skipped": False,
                "artifact_id": artifact_id,
                "artifact": artifact,
                "deliveries": deliveries,
                "fingerprint": plan.fingerprint,
                "app_version": info.version_name,
                "bundle_version": plan.bundle_version,
                "patch_count": len(plan.selected),
                "applied_patches": (result or {}).get("appliedPatches") or [],
                "peak_rss_mb": run.peak_rss_mb,
                "elapsed_seconds": elapsed,
                "warnings": plan.warnings,
            }
        finally:
            remove_tree(workdir)

    # -- delivery --------------------------------------------------------
    def _delivery_records(self, artifact_id: int) -> list[dict]:
        return self.db.query("SELECT * FROM deliveries WHERE artifact_id=? ORDER BY id", (artifact_id,))

    def _send_one(
        self, delivery: dict, artifact: dict, caption: str, log, retries: int = 3,
        history_id: int | None = None,
    ) -> dict:
        from .telegram import Destination

        destination = self.db.loads(delivery["destination_json"], {}) or {}
        dest = Destination(
            chat_id=str(destination.get("chat_id") or ""),
            message_thread_id=str(destination.get("message_thread_id") or "") or None,
            label=destination.get("label"),
        )
        last_error = None
        for attempt in range(retries):
            try:
                result = self.telegram.send_document(artifact, dest, caption)
                self.db.execute(
                    "UPDATE deliveries SET status='sent', attempts=attempts+1, error=NULL, message_id=?, updated_at=? WHERE id=?",
                    (str(result.get("message_id") or ""), iso(), delivery["id"]),
                )
                if history_id is not None:
                    self.db.finish_delivery(history_id, "sent", str(result.get("message_id") or ""))
                log(f"Telegram delivery to {dest.chat_id} succeeded (message {result.get('message_id')})")
                return {"id": delivery["id"], "status": "sent", "message_id": result.get("message_id")}
            except DeliveryError as exc:
                last_error = str(exc)
                self.db.execute(
                    "UPDATE deliveries SET attempts=attempts+1, error=?, updated_at=? WHERE id=?",
                    (last_error[:1000], iso(), delivery["id"]),
                )
                if "self-hosted Bot API" in last_error or attempt == retries - 1:
                    break
                time.sleep(2 ** attempt)
            except Exception as exc:
                last_error = str(exc)
                self.db.execute(
                    "UPDATE deliveries SET attempts=attempts+1, error=?, updated_at=? WHERE id=?",
                    (last_error[:1000], iso(), delivery["id"]),
                )
                break
        self.db.execute(
            "UPDATE deliveries SET status='failed', error=?, updated_at=? WHERE id=?",
            ((last_error or "delivery failed")[:1000], iso(), delivery["id"]),
        )
        if history_id is not None:
            self.db.finish_delivery(history_id, "failed", error=last_error or "delivery failed")
        log(f"Telegram delivery to {dest.chat_id} failed: {last_error}")
        return {"id": delivery["id"], "status": "failed", "error": last_error}

    def deliver(self, artifact: dict, profile: dict, log, previous_version: str | None = None) -> list[dict]:
        destinations = self.telegram.destinations(profile)
        if not destinations:
            log("No Telegram destination configured; artifact kept locally")
            return []
        caption = self.telegram.caption(profile, artifact, artifact.get("bundle_version") or "", previous_version)
        results = []
        for destination in destinations:
            dest_json = destination.to_dict()
            history, state = self.db.claim_delivery(
                artifact, dest_json, destination.chat_id, destination.message_thread_id or ""
            )
            if state == "sent":
                log(f"Telegram delivery to {destination.chat_id} already recorded; skipping duplicate upload")
                results.append(
                    {"id": history["id"], "status": "sent", "message_id": history.get("message_id"),
                     "already_delivered": True}
                )
                continue
            if state == "sending":
                log(f"Telegram delivery to {destination.chat_id} is in an uncertain/interrupted state; skipping")
                results.append(
                    {"id": history["id"], "status": "skipped", "already_delivered": False,
                     "reason": "delivery state is uncertain after an interrupted attempt"}
                )
                continue
            delivery_id = self.db.execute(
                "INSERT INTO deliveries(artifact_id,destination_json,status,attempts,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (artifact["id"], self.db.dumps(dest_json), "pending", 0, iso(), iso()),
            )
            row = self.db.query_one("SELECT * FROM deliveries WHERE id=?", (delivery_id,))
            results.append(self._send_one(row, artifact, caption, log, history_id=history["id"]))
        return results

    def retry_deliveries(self, artifact_id: int, log) -> dict:
        artifact = self.db.query_one("SELECT * FROM artifacts WHERE id=?", (artifact_id,))
        if not artifact:
            raise PipelineError("Artifact not found")
        profile = self.db.query_one("SELECT * FROM profiles WHERE id=?", (artifact["profile_id"],))
        if not profile:
            raise PipelineError("Profile not found")
        destinations = self.telegram.destinations(profile)
        if not destinations:
            raise PipelineError("Telegram is not enabled or no destination is configured")
        caption = self.telegram.caption(profile, artifact, artifact.get("bundle_version") or "")
        existing = self._delivery_records(artifact_id)
        results = []
        by_chat = {
            (str((self.db.loads(row["destination_json"], {}) or {}).get("chat_id")),
             str((self.db.loads(row["destination_json"], {}) or {}).get("message_thread_id") or "")): row
            for row in existing
        }
        for destination in destinations:
            history, state = self.db.claim_delivery(
                artifact, destination.to_dict(), destination.chat_id, destination.message_thread_id or ""
            )
            if state == "sent":
                results.append(
                    {"id": history["id"], "status": "sent", "message_id": history.get("message_id"),
                     "already_delivered": True}
                )
                continue
            if state == "sending":
                results.append(
                    {"id": history["id"], "status": "skipped",
                     "reason": "delivery state is uncertain after an interrupted attempt"}
                )
                continue
            row = by_chat.get((destination.chat_id, destination.message_thread_id or ""))
            if row is None:
                delivery_id = self.db.execute(
                    "INSERT INTO deliveries(artifact_id,destination_json,status,attempts,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (artifact_id, self.db.dumps(destination.to_dict()), "pending", 0, iso(), iso()),
                )
                row = self.db.query_one("SELECT * FROM deliveries WHERE id=?", (delivery_id,))
            elif row["status"] == "sent":
                results.append({"id": row["id"], "status": "sent", "message_id": row.get("message_id")})
                continue
            else:
                self.db.execute(
                    "UPDATE deliveries SET status='pending', updated_at=? WHERE id=?", (iso(), row["id"])
                )
            results.append(self._send_one(row, artifact, caption, log, history_id=history["id"]))
        return {"artifact_id": artifact_id, "deliveries": results}

    # -- retention -------------------------------------------------------
    def prune(self, profile: dict, log) -> None:
        keep_count = max(1, int(profile.get("retention_count") or self.db.get_int("retention_count", 3)))
        keep_days = max(0, int(profile.get("retention_days") or self.db.get_int("retention_days", 180)))
        rows = self.db.query(
            "SELECT * FROM artifacts WHERE profile_id=? ORDER BY created_at DESC, id DESC",
            (profile["id"],),
        )
        now = utc_now()
        for index, artifact in enumerate(rows):
            if index == 0:
                continue  # never delete the newest successful artifact
            too_many = index >= keep_count
            too_old = False
            if keep_days:
                created = parse_iso(artifact.get("created_at"))
                too_old = bool(created and (now - created).days > keep_days)
            if not (too_many or too_old):
                continue
            path = Path(artifact["path"])
            self.db.execute("DELETE FROM artifacts WHERE id=?", (artifact["id"],))
            try:
                ensure_under(path, self.cfg.data_dir)
                path.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass
            log(f"Pruned old artifact {artifact['filename']}")
