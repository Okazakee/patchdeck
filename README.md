# PatchDeck

Self-hosted APK patch automation for **Morphe-compatible** patch bundles. PatchDeck is a small server-side alternative to patching by hand with Morphe Manager: it discovers compatible app versions, downloads the original APK, runs the official Morphe CLI, signs the result with a persistent key, keeps a build history, and optionally delivers the APK to Telegram.

It is deliberately small: Python standard library only, SQLite, a vanilla HTML/CSS/JS UI, one container, and no LLM or external SaaS dependency.

> PatchDeck is an independent project. It is **not** affiliated with Morphe or any app vendor. Morphe, its CLI and its patch bundles are separate upstream projects under their own licenses. PatchDeck invokes the CLI as an external process and does not redistribute patched applications.

## What it does

- Tracks one or more **application profiles** (YouTube, YouTube Music, Reddit, or any app supported by a patch source).
- Manages **patch sources**: GitHub/GitLab repositories, Morphe metadata JSON URLs, and local `.mpp`/`.rvp` bundles.
- Reads the official `patches-list.json` metadata when available and falls back to the CLI's `list-patches` output for third-party bundles.
- Resolves the newest app version that is actually supported by all selected patches.
- Downloads the original APK/APKM/XAPK from archive.org, APKPure or (opt-in per profile) APKMirror through a FlareSolverr sidecar, validates package, version, ABI and signing certificate.
- Runs Morphe CLI sequentially, signs with a persistent keystore, verifies the signed APK, and stores it atomically.
- Converts split-base results into standalone universal APKs: merges the bundle's ABI native libraries, removes the split requirements from the binary manifest, enables native-library extraction and re-signs before delivery.
- Skips builds when the deterministic fingerprint has not changed.
- Sends successful builds to Telegram, with retry support and an optional self-hosted Bot API server for files over 50 MB.
- Exposes every operation through a JSON REST API, plus a no-build-step web UI.
- Ships a Hermes skill so the same operations can be driven from natural language.

## Architecture

```text
 Browser / curl / Hermes
          │
          ▼
  ┌───────────────────┐       ┌─────────────────────────────┐
  │  HTTP API + UI    │──────▶│ SQLite: sources, profiles,  │
  │  (stdlib server)  │       │ jobs, artifacts, deliveries │
  └─────────┬─────────┘       └─────────────────────────────┘
            │
            ▼
  ┌───────────────────┐       ┌─────────────────────────────┐
  │  Sequential job   │──────▶│ Source manager              │
  │  worker + cron    │       │ GitHub/GitLab/metadata/.mpp │
  └─────────┬─────────┘       └─────────────────────────────┘
            │
            ▼
  ┌───────────────────┐       ┌─────────────────────────────┐
  │ Provider resolver │──────▶│ archive.org · APKPure       │
  │ + APK validation  │       │ manual URL · upload         │
  └─────────┬─────────┘       └─────────────────────────────┘
            │
            ▼
  ┌───────────────────┐       ┌─────────────────────────────┐
  │ Morphe CLI (Java) │──────▶│ options.json + .mpp bundles │
  │ patch + sign      │       └─────────────────────────────┘
  └─────────┬─────────┘
            ▼
  ┌───────────────────┐       ┌─────────────────────────────┐
  │ apksigner verify  │──────▶│ Atomic artifact + SHA-256   │
  │ cert == keystore  │       │ retention + history         │
  └─────────┬─────────┘       └─────────────────────────────┘
            ▼
       Telegram delivery (optional)
```

## Quick start

Requirements: Docker with Compose, about 1 GB free disk for the image and at least 2–4 GB for builds. A 64-bit amd64 or arm64 host is fine; Java and the patching tooling are architecture-independent.

```bash
git clone <your-fork-url> patchdeck
cd patchdeck
cp .env.example .env
docker compose up -d
```

Read the generated API token:

```bash
cat data/api_token
```

Open `http://127.0.0.1:3180`, paste the token, then:

1. Go to **Sources**, add `MorpheApp/morphe-patches` if it is not already present, and wait for the refresh job to finish.
2. Open **Apps → + Add app** and enter a display name and package (for example `com.google.android.apps.youtube.music`).
3. Open the profile, choose **Patches**, keep **Default** or switch to **Custom**, and save.
4. Press **Check** first, then **Build**.

The default compose binding is loopback-only. Put Nginx Proxy Manager or another reverse proxy in front if you need remote access.

### Portainer

Create a stack from this repository and use the same `compose.yaml`. Add the environment variables from `.env.example`, map a persistent volume to `/data`, and publish the port to your proxy. Do not mount the Docker socket and do not run the container privileged.

## Configuration

Runtime settings live in SQLite and are editable from **Settings**. Environment variables cover bootstrap and container wiring:

- `PATCHDECK_DATA_DIR` — persistent data root (default `/data`).
- `PATCHDECK_TOKEN` — API token; if empty, generated at `data/api_token`.
- `PATCHDECK_PORT` / `PATCHDECK_BIND` — HTTP listener.
- `PATCHDECK_TZ` — default timezone (`Europe/Rome`).
- `PATCHDECK_CLI_JAR` / `PATCHDECK_APKSIGNER_JAR` — tool paths in the image.
- `PATCHDECK_JAVA_OPTS` — JVM heap, default `-Xmx4g`; compose uses `-Xmx3g` inside a 4 GB limit.
- `PATCHDECK_GITHUB_TOKEN` — optional GitHub API token, raises source-refresh rate limits.
- `PATCHDECK_MAX_UPLOAD_MB` — manual upload limit.
- `TELEGRAM_BOT_TOKEN` — optional environment fallback for the bot token. Keep real secrets out of the service `.env` and compose file; this deployment stores the token in `~/hermes-workspace/.secrets/patchdeck.env` (mode `0600`).

Everything persistent is under the data directory:

```text
data/
├── api_token            # generated API token, mode 0600
├── keystore.jks         # signing identity, mode 0600
├── keystore.pass        # keystore password, mode 0600
├── patchdeck.db         # SQLite
├── artifacts/<profile>/ # signed APKs
├── bundles/source-*/    # cached .mpp bundles
├── logs/job-*.log       # build logs
├── morphe/              # Morphe CLI cache
├── tmp/                 # per-job scratch, removed after the job
└── uploads/             # manual APK uploads
```

## Patch sources

Supported source kinds:

- **GitHub repository** — `owner/repo`; PatchDeck reads the latest stable or prerelease release, downloads the `.mpp` asset, verifies the GitHub asset digest when present, and tries `patches-list.json` at the release tag.
- **GitLab project** — similar, using release asset links and raw metadata.
- **Metadata URL** — a JSON document with `version` and `download_url` (the Morphe `patches-bundle.json` shape).
- **Local bundle** — upload a `.mpp`/`.rvp` from the Sources page.

Sources are **untrusted by default** except the pre-installed official Morphe source. A source must be trusted before its patches can run. Refresh is queued as a background job; source metadata and the bundle digest are stored in SQLite.

Official Morphe metadata (`patches-list.json`) supplies option types, defaults, allowed values, experimental targets, signing certificates and package display names. For third-party `.mpp` files without that JSON, PatchDeck parses the CLI's text output; experimental flags and signing certificates may then be unavailable and the CLI remains the final compatibility gate.

## APK discovery

Provider order defaults to `archive_org,apkpure` and is configurable globally or per profile.

- **archive.org** — the public `jhc-apks` item. It provides exact app versions and architecture-specific or universal files, with no CAPTCHA and no browser automation. This is the primary source.
- **APKPure** — `apkpure.net` version pages plus the `d.apkpure.com` versionCode download endpoint. Used as a fallback and for versions not present in the archive.
- **APKMirror** — opt-in per profile (`provider_order=apkmirror`). It uses a FlareSolverr sidecar to solve Cloudflare, then `curl_cffi` with the returned cookies to download the signed bundle. This is the fallback for packages where APKPure only serves a 32-bit split (X/Twitter).
- **Manual URL** — a direct APK/APKM/XAPK URL stored on the profile.
- **Manual upload** — upload an authorized APK from the profile page; the build uses it instead of discovery.

APKMirror is intentionally not implemented. From this VPS it returns HTTP 403 and requires a browser/FlareSolverr-style workaround, which conflicts with the "no browser automation as a mandatory dependency" constraint. Google Play download libraries were rejected because they require account credentials and add ToS/operational risk.

Every downloaded source APK is checked for package name, version name, architecture, ZIP integrity and, when the metadata supplies it, the original signing certificate. A split bundle is accepted; its base is patched and its ABI native libraries are merged into a universal APK. A standalone split base without the matching bundle is rejected instead of being published as an un-installable APK. `APKM` sources prefer split bundles.

## Application profiles and patches

A profile stores display name, package, enabled state, source IDs, channel, optional app-version pin, architecture, provider order, patch mode, custom selection/options, schedule, Telegram destinations, retention and experimental-target preference. Multiple profiles may use the same package with different sources or options.

**Default mode** uses upstream recommended patches. **Custom mode** stores per-patch enable flags and option values. Selections are keyed by patch name (and scope when upstream exposes duplicate names); if a patch disappears or is renamed, the build reports the missing keys instead of silently dropping the user's configuration. New upstream patches follow their default state. Patch options are validated against the metadata's type, required flag and allowed values.

Architecture choices: `arm64-v8a`, `armeabi-v7a`, `x86`, `x86_64`, `universal`, `auto`, or a comma-separated list. They refer to the **target Android APK**, never the Docker host. The default is `arm64-v8a`. Selected architectures are passed to the CLI as `--striplibs`.

## Scheduling

Schedules are per profile: `manual`, `daily`, `weekly` (Monday), `monthly` (day 1), a five-field `cron` expression, or `disabled`. Timezone defaults to `Europe/Rome`. The scheduler is built in and independent of Hermes.

The scheduler queues a normal build; the deterministic fingerprint (app version, source bundle digests, selected patches/options, CLI version, architecture and signing certificate) prevents duplicate builds and duplicate Telegram uploads. The precheck runs before provider discovery, so an unchanged profile skips quickly. Failed builds never replace the last successful artifact.

## Telegram

Configure the bot token, default chat ID and optional forum topic in **Settings**. The token can also come from `TELEGRAM_BOT_TOKEN` in the environment; this deployment keeps it in `~/hermes-workspace/.secrets/patchdeck.env`, not in the service `.env`. Per-profile destinations override the global one. `GET/PATCH /api/settings` never returns the token.

The cloud Bot API allows 50 MB per document; YouTube-sized APKs will exceed it. For larger files, run the optional local Bot API profile:

```bash
docker compose --profile telegram-local up -d
```

Set `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` in `.env`, then point **Bot API base** at `http://telegram-bot-api:8081`. Delivery failures keep the artifact and can be retried from History without rebuilding. Telegram delivery is covered by a mock Bot API test; a real bot token is required for production delivery.

### Delivery idempotency

`data/patchdeck.db` contains a `delivery_history` ledger keyed by **artifact SHA-256 + chat ID + forum topic ID**. A successful upload is recorded before the job is considered complete; after a restart, container recreation, redeployment or migration the same APK is never uploaded to the same destination again. The ledger survives artifact retention because it is not tied to the artifact file.

Legacy `deliveries` rows with `status=sent` are backfilled automatically on startup. Failed deliveries can be retried; an interrupted `sending` entry is deliberately not auto-resent because the upload may have reached Telegram before the process died. The per-artifact view is exposed at `GET /api/artifacts/{id}/deliveries`.

## REST API

All endpoints except `/api/health` need `Authorization: Bearer <token>`. JSON errors have the shape `{"error": {"code": "...", "message": "..."}}`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health` | public health/version/CLI status |
| GET | `/api/dashboard` | profiles, job counts, recent jobs, sources |
| GET/POST | `/api/profiles` | list/create profiles |
| GET/PATCH/DELETE | `/api/profiles/{id}` | read/update/delete profile |
| GET | `/api/profiles/{id}/patches` | available patches, options, selection |
| POST | `/api/profiles/{id}/check` | queue update check |
| POST | `/api/profiles/{id}/build` | queue build (`force`, `upload_id`) |
| GET | `/api/profiles/{id}/artifacts` | artifacts for a profile |
| GET/POST | `/api/sources` | list/add sources |
| POST | `/api/sources/{id}/refresh` | queue source refresh |
| GET | `/api/sources/{id}/patches` | cached catalog |
| POST | `/api/sources/upload` | upload a local `.mpp`/`.rvp` |
| GET | `/api/jobs` | job history (`status`, `profile_id`, `kind`) |
| GET | `/api/jobs/{id}` | job detail, result, artifact, deliveries |
| GET | `/api/jobs/{id}/log` | log (`?full=1` for the whole file) |
| POST | `/api/jobs/{id}/retry-delivery` | retry Telegram delivery |
| GET | `/api/artifacts/{id}/deliveries` | persistent per-destination delivery ledger |
| GET | `/api/artifacts/{id}/download` | download signed APK |
| POST | `/api/uploads` | raw APK upload (`X-Filename` header) |
| GET/PATCH | `/api/settings` | global settings (token redacted) |
| POST | `/api/settings/telegram/test` | send a test message |
| POST | `/api/settings/token` | rotate API token |

Example:

```bash
TOKEN=$(cat data/api_token)
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:3180/api/dashboard
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d '{}' http://127.0.0.1:3180/api/profiles/1/check
```

The Hermes skill in [`hermes-skill/SKILL.md`](hermes-skill/SKILL.md) maps natural-language operations to these endpoints.

## Signing keys

The keystore is created once, on first start, and never regenerated automatically. Future builds signed with the same key install over previous builds. Back up both files together:

```bash
docker compose stop patchdeck
tar czf patchdeck-signing-backup.tgz -C data keystore.jks keystore.pass
docker compose start patchdeck
```

Store the archive offline. To restore, put both files back with the same names and permissions (`0600`); do not let PatchDeck create a fresh key while the old one is missing. If the keystore is lost, Android will reject an update signed with a different key.

## Security

- Non-root container user; no Docker socket, no privileged mode, no host mounts beyond `/data`.
- API token required for all sensitive endpoints; constant-time comparison; secrets are never included in API output or logs.
- Patch sources are untrusted until explicitly marked trusted; bundle SHA-256 is stored and GitHub asset digests are verified when provided.
- URL validation blocks loopback/private/link-local destinations by default; private URLs need an explicit setting (for example a local metadata server).
- Downloads have size limits and timeouts; path traversal is blocked by resolving paths under the data root.
- Subprocesses are executed without a shell; temporary directories are per-job and cleaned in `finally`.
- Signed output is verified with `apksigner`, and the certificate must match the persistent keystore.
- Retention never removes the newest successful artifact.

The container runs the officially downloaded Morphe CLI and the patch bundles you add. Those are executable third-party code; review sources before trusting them. Use PatchDeck only for applications you are authorized to modify.

## Known limitations

- APKMirror is opt-in and requires a reachable FlareSolverr sidecar; it is not in the default provider order.
- The archive.org catalog does not contain every app/version; APKPure is best-effort and can rate-limit or change markup.
- Google Play downloads, ADB installs and root/Magisk module generation are out of scope.
- Split-base conversion uses APKEditor for full-resource universal APKs; the internal ABI-only helper is a fallback when APKEditor is unavailable. A standalone split base without the matching bundle is rejected.
- Telegram cloud delivery is limited to 50 MB per file; use the optional local Bot API server.
- Third-party `.mpp` bundles without `patches-list.json` expose less metadata (notably experimental flags and original signing certificates).
- The web UI has no multi-user accounts: one API token, intended for a private self-hosted deployment.
- Only one build runs at a time by design (bounded peak memory).

## Troubleshooting

- **`/api/health` fails** — check `docker compose logs patchdeck`; the healthcheck runs the same endpoint inside the container.
- **Source refresh fails** — transient DNS/network errors are retried; if it persists, check the container can reach `api.github.com` and `archive.org`. Refresh is queued, so inspect the job log in History.
- **No compatible version** — refresh the source, check the patch selection's target intersection, or pin a version that the bundle declares.
- **Patch run fails** — read the job log. The CLI remains the authority on compatibility; a selected patch may require a different app version or a different source.
- **Telegram "too large"** — configure the local Bot API profile and API base; the artifact is kept locally.
- **`signature verification failed`** — do not reuse an artifact from a different keystore; restore `keystore.jks` + `keystore.pass` from backup.
- **Disk growth** — lower retention count/days; the newest artifact is always kept. Cached bundles remain after source deletion and can be removed from `data/bundles` when no source uses them.

## Updating

```bash
git pull
docker compose build
docker compose up -d
```

The data volume and keystore stay in place. Pin a new Morphe CLI version in the `Dockerfile` build args when you intentionally upgrade the patcher; changing it changes the build fingerprint and triggers one rebuild per profile.

## Migrating an installation

Treat `data/` as the complete state: `patchdeck.db` (profiles, jobs, artifacts, **delivery ledger**), `keystore.jks` + `keystore.pass`, `bundles/`, `artifacts/`, `uploads/`, `logs/`, and `api_token`. Copy it only while the source service is stopped so SQLite WAL is not split across two hosts:

```bash
# old host
cd /path/to/patchdeck
docker compose stop patchdeck
tar czf /tmp/patchdeck-data.tgz -C . data
sha256sum /tmp/patchdeck-data.tgz

# new host — same or newer PatchDeck version
tar xzf patchdeck-data.tgz -C /path/to/patchdeck
chmod 600 data/keystore.pass data/api_token
docker compose up -d
```

Set `PATCHDECK_SCHEDULER=0` in the new host's `.env` while validating, then restart with `PATCHDECK_SCHEDULER=1` only after the old instance is stopped. Verify `/api/health`, the profile list, and `GET /api/artifacts/{id}/deliveries` before enabling the scheduler on the new host. **Never run both schedulers at once**: stop the old container first, or set every old profile to `schedule=disabled`. After the new instance is verified, remove the old deployment and keep the tarball as a rollback. The delivery ledger is enforced inside the copied database, so even a migrated artifact with the same SHA-256 will not be re-uploaded to a destination that already received it.

## Measured on the test VPS

Measurements from the actual deployment on a 4-vCPU / 7.6 GB Debian 13 VPS (2026-12-03), not estimates:

- Docker image: **557,002,903 bytes** (~531 MiB).
- Idle container: **23–57 MiB RSS**, **0.01–0.12% CPU**.
- YouTube Music `9.30.53`, 62 official patches: **~185 s** wall clock cold (provider discovery + download), patch phase **14.8 s**, peak JVM RSS **976 MB**, artifact **78,915,459 bytes**.
- Same build locally outside Docker: **28.4 s** wall clock, peak **1,076 MB** (network/provider calls were warm).
- Persistent data after one build + one source bundle: **~95 MB** (76 MB artifact + 19 MB bundle + DB/logs).

These numbers will vary with network conditions and app size.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

42 tests cover version ordering, metadata parsing, default/custom selection, duplicate-name handling, option validation, fingerprinting, APK binary manifest parsing, split bundle inspection, provider fallback/preference, scheduling/cron, CLI argument construction, Telegram multipart delivery and API authentication/UI static serving.

The Docker e2e test used the real official bundle and a real YouTube Music APK; see the measured section above. APKMirror, real Telegram delivery, and the optional local Bot API container are not claimed as tested.

## License

PatchDeck source is MIT-licensed; see [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE). Morphe and its patches remain under their own licenses and are invoked as external tools; no Morphe code is included in this repository.
