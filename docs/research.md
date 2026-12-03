# Research and technical decisions

Research date: 2026-12-03. Upstream versions change; pin or re-check before relying on exact numbers.

## Morphe ecosystem

- **Morphe Desktop / CLI** (`MorpheApp/morphe-desktop`): the official CLI is the `morphe-desktop-*-all.jar`; it embeds the patcher. The latest stable at research time was **v2.6.3** (`morphe-desktop-2.6.3-all.jar`, 48,818,127 bytes, SHA-256 `21f8c7a3...54628`). It requires **Java 21+**. The CLI exposes `patch`, `list-patches`, `list-versions`, `options-create` and `utility`.
- **Patching behavior** (verified with `--help`, the upstream source, and real runs):
  - `patch -p bundle.mpp -o out.apk -r result.json input.apk` patches and signs.
  - Signing accepts `--keystore`, `--keystore-password`, `--keystore-entry-alias`, `--keystore-entry-password`; the default signer is `Morphe`. `--unsigned` exists but is unsuitable here.
  - Split bundles (`.apkm`/`.xapk`/`.apks`) are merged by the CLI. A standalone APK is still preferred when the patches declare `APK_REQUIRED`.
  - Selection can be expressed with `--exclusive`, `--ei <index>` / `--di <index>` or `-e`/`-d` names. Indexes are **local to the preceding `-p` bundle**, despite the help text calling them "combined"; this was verified in `PatchCommand.kt` and `PatchEngine.filterBundlePatches`.
  - `--options-file` is a JSON array of `{meta, patches: {name: {enabled, options}}}`. `options-create` generates a compatible starting file. Name collisions are an upstream limitation: duplicate patch names are keyed by name, so PatchDeck detects duplicates and disables the unwanted sibling by index.
- **Patch metadata**:
  - `patches-list.json` is the structured official format. At research time Morphe Patches **v2.4.0** had **266 patches** across **YouTube**, **YouTube Music** and **Reddit**. Each patch carries `name`, `description`, `default`, `compatiblePackages` (`packageName`, `name`, `apkFileType`, `signatures`, `targets` with `version`, `isExperimental`, `minSdk`), and `options` (`key`, `type`, `default`, `values`, `required`).
  - Stable default-version intersections at research time: YouTube `21.30.216, 21.28.208, 21.23.492, 20.51.39, 20.26.46`; YouTube Music `9.30.53, 9.20.53, 9.15.51`; Reddit `2026.40.0, 2026.37.0, 2026.24.0, 2026.10.0`.
  - `patches-bundle.json` is a small release descriptor (`version`, `download_url`, `public_key`, `signature_download_url`) but does not contain the patch list. `signature_download_url` was empty for the stable release examined; GitHub asset digests (`sha256:...`) were available and are verified.
  - `.mpp` is a JAR-like ZIP with classes and a `META-INF/MANIFEST.MF` containing `Name`, `Version`, `Patcher-Version`, `License`, etc. It was **not JAR-signed** for the official v2.4.0 asset; integrity therefore comes from the release asset digest plus source trust.
- **Morphe Manager docs** (`MorpheApp/morphe-manager/docs`): source URLs are GitHub/GitLab repositories or direct JSON metadata; local `.mpp` sources do not auto-update; multiple-source selections are supported but risky; patching is followed by saving/signing with the same keystore; updates install over previous builds only while the keystore is unchanged. These behaviors informed the profile/source model and fingerprint.
- **License/trademark**: Morphe Patches is GPLv3 with additional GPL §7 branding restrictions (no "Morphe" in derivative branding). PatchDeck is an independent service name, invokes the official CLI/patches externally, and includes no Morphe code. The project license is MIT; see `NOTICE`.

## Existing automation projects

- **subashbuilds/Morphe-Builder** (MIT): Python + GitHub Actions, APKMirror downloads with FlareSolverr, version ranking with `list-versions`, architecture/DPI selection, multi-source patching, GitHub Releases. Good reference for version ranking and source layout; not a server.
- **nvbangg/builder-for-morphe** (GPLv3): GitHub Actions wrapper around `uni-apks`; not reused (license and scope).
- **j-hc/revanced-magisk-module** (GPLv3): uses archive.org `archive-dlurl` and APKMirror; confirms the j-hc archive as a CI-friendly original-APK source. Not reused.
- **zebz213/Morphe-APK-Builder** (shell): non-root APK builds, own signing key; confirms standalone APK + persistent key workflow.
- **iamwaqargulzar/auto-morphe-apk-builds**, **X-Abhishek-X/Morphe-Automated-Build-Scripts**: GitHub Actions builders, no server-side API/scheduler.

No mature self-hosted API/scheduler/Telegram service was found, so PatchDeck was built as a small server rather than adapting a CI workflow.

## APK discovery findings

- **archive.org `jhc-apks`** is the most reliable automated source for the target apps. Metadata API (`https://archive.org/metadata/jhc-apks`) lists files such as:
  - `com.google.android.youtube-21.30.216-all.apk` (198,948,665 bytes)
  - `com.google.android.apps.youtube.music-9.30.53-arm64-v8a.apk` (68,436,587 bytes)
  - `com.reddit.frontpage-2026.40.0-all.apkm` (84,113,423 bytes)
  It supports exact versions, architecture-specific or universal files, and direct downloads without CAPTCHA.
- **APKPure**: `https://apkpure.net/<slug>/<package>/versions` exposes `data-dt-version` and `data-dt-version-code`; `https://d.apkpure.com/b/APK/<package>?versionCode=<code>` serves a specific APK (and `/b/XAPK/...` a split bundle). A full desktop Chrome User-Agent is required; `.com` can be Cloudflare-blocked, `.net` worked. This is best-effort and may change.
- **APKMirror**: `https://www.apkmirror.com/apk/google-inc/youtube/` returned **HTTP 403** from the VPS. subashbuilds uses FlareSolverr; that would add a browser service and is rejected by the project constraints.
- **Google Play APIs** (`89z/googleplay`, `NoMore201/googleplay-api`): require Google account credentials and carry ToS/account risk; rejected.
- **APK variants**: standalone APKs are the primary target. APKM/XAPK are accepted where the upstream metadata says `APKM` (Reddit); the CLI merges them. A split bundle is rejected for `APK_REQUIRED` apps.
- **Signing certificates**: `patches-list.json` supplies expected original signer SHA-256 hashes. `apksigner verify --print-certs` is used to validate downloaded source APKs against those hashes when present. Patched outputs are verified against the PatchDeck keystore.

## Android tooling

- `apksigner.jar` from Android build-tools **35.0.0** (`android-15/lib/apksigner.jar`, 1,074,241 bytes, SHA-256 `00ef9948...deae7`) is pure Java and runs on both amd64 and arm64 hosts. It is fetched at image build time from the Google/edgedl mirror; no Android SDK is installed.
- The Morphe CLI performs alignment before signing. No separate `zipalign` binary is required.
- The host's CPU architecture is never used for APK selection; profile architecture is passed to `--striplibs`.

## Runtime and dependencies

- **Python 3.12 standard library only** (SQLite, `http.server`, `urllib`, `zipfile`, `subprocess`, `zoneinfo`). No web framework, no ORM, no frontend bundler.
- **Java 21 headless JRE** (`openjdk-21-jre-headless` on Debian trixie). The image is built from `python:3.12-slim-trixie`; `keytool` is present for first-run keystore generation.
- SQLite was chosen over Postgres/Redis; the workload is a single sequential worker and a private deployment.
- The scheduler is an in-process thread with a five-field cron parser. Monthly default is day 1 at 04:00 local; timezone default `Europe/Rome`.
- Docker image measured at **557,002,903 bytes**; idle container **23–57 MiB RSS**, **0.01–0.12% CPU**.

## Telegram

- Cloud Bot API document limit: **50 MB**. `sendDocument` is multipart; PatchDeck streams the file rather than loading it into memory.
- A self-hosted Bot API server (TDLib) supports larger uploads. The compose file includes an optional `telegram-local` profile using `aiogram/telegram-bot-api`; it is not required for normal operation.
- Delivery retries are bounded; the artifact is preserved on failure and can be retried from History without rebuilding.

## Rejected architecture options

- React/Next/Vue/Angular, bundlers, CDNs — violates the no-frontend-build constraint and adds supply-chain weight.
- Redis/Postgres/Kubernetes/message brokers/microservices — unnecessary for one sequential worker.
- LLM at runtime/MCP server — the REST API + Hermes skill covers natural-language operations without runtime model dependency.
- Browser automation as a mandatory dependency — rejected; archive.org + APKPure cover the tested paths.
- Reimplementing the patcher — rejected; the official CLI is the compatibility and signing authority.
- Generating a new keystore on every start — rejected; it would break install-over-update.

## Verification notes

- Real official bundle v2.4.0 was downloaded and parsed: 266 patches, 3 packages.
- Real YouTube Music 9.30.53 arm64 APK was patched with 62 default patches, signed and verified; artifact 78,915,459 bytes.
- The service container built and patched the same app end-to-end; duplicate build precheck returned `skipped` without provider discovery.
- 42 unit tests pass. Real Telegram delivery, APKMirror, and the optional local Bot API container were not tested with live credentials/services.
