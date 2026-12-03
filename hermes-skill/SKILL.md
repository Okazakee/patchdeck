---
name: patchdeck
description: "Use when managing PatchDeck APK patching."
version: 1.0.0
platforms: [linux]
author: Aether
license: MIT
metadata:
  hermes:
    tags: [android, apk, morphe, patching, telegram, self-hosted]
    related_skills: [github-workflow]
---

# PatchDeck

PatchDeck is the self-hosted APK patch service at `http://127.0.0.1:3180` (container `patchdeck`, data `/home/debian/services/patchdeck/data`). It wraps the official Morphe CLI with profiles, patch sources, scheduling, build history and Telegram delivery.

Always use the REST API. Never edit its SQLite database or files directly.

## When to Use

Use when Cristian asks to check, build, schedule, inspect, download or deliver patched Android APKs managed by PatchDeck, or to inspect its sources, jobs, artifacts or Telegram settings.

## Connection

```bash
PD=http://127.0.0.1:3180
PD_TOKEN=$(cat /home/debian/services/patchdeck/data/api_token)
pd() { curl -fsS -H "Authorization: Bearer $PD_TOKEN" -H 'Content-Type: application/json' "$@"; }
```

Never print `PD_TOKEN` in chat. If the service is not running:

```bash
cd /home/debian/services/patchdeck && docker compose up -d
curl -sS http://127.0.0.1:3180/api/health
```

## Core reads

```bash
pd "$PD/api/dashboard"
pd "$PD/api/profiles"
pd "$PD/api/profiles/1"
pd "$PD/api/profiles/1/patches"       # patches + options + current selection
pd "$PD/api/sources"
pd "$PD/api/jobs?limit=20"
pd "$PD/api/jobs/42"
pd "$PD/api/jobs/42/log?full=1"
pd "$PD/api/artifacts/7/deliveries"   # persistent delivery ledger (SHA + destination)
pd "$PD/api/settings"                  # telegram_token is never returned
```

Profile fields worth reading: `package`, `latest_supported`, `update_available`, `patch_count`, `warnings`, `missing_patches`, `conflicts`, `next_run_at`, `last_artifact`.

## Actions

All actions return `{"job_id": N}` with HTTP 202. A `409 {"code":"busy"}` means that profile/source already has a queued/running job; do not retry in a loop.

```bash
# Check every enabled profile
pd -X POST "$PD/api/actions/check-all" -d '{}'

# Build every enabled profile; {"force":true} ignores the fingerprint
pd -X POST "$PD/api/actions/build-all" -d '{}'

# One profile
pd -X POST "$PD/api/profiles/1/check" -d '{}'
pd -X POST "$PD/api/profiles/1/build" -d '{}'
pd -X POST "$PD/api/profiles/1/build" -d '{"force":true}'

# Source refresh (asynchronous; source metadata is not updated until the job finishes)
pd -X POST "$PD/api/sources/1/refresh" -d '{}'

# Retry Telegram for a job's artifact
pd -X POST "$PD/api/jobs/42/retry-delivery" -d '{}'
```

Jobs run one at a time. Tell the user a build is queued; poll `GET /api/jobs/{id}` until `status` is `success`, `failed` or `skipped`. Do not claim completion before that.

## Add a profile

```bash
pd -X POST "$PD/api/profiles" -d '{
  "name": "YouTube Music",
  "package": "com.google.android.apps.youtube.music",
  "source_ids": [1],
  "channel": "stable",
  "arch": "arm64-v8a",
  "patch_mode": "default",
  "schedule": "monthly",
  "schedule_time": "04:00",
  "timezone": "Europe/Rome",
  "telegram_json": []
}'
```

`source_ids: []` means all enabled sources. Set `patch_mode` to `custom` only after choosing patches from `GET /api/profiles/{id}/patches`.

## Custom patch selection

Read the catalog, then PATCH the profile with `patch_selection` keys prefixed by source ID:

```bash
pd -X PATCH "$PD/api/profiles/1" -d '{
  "patch_mode": "custom",
  "patch_selection": {
    "version": 1,
    "patches": {
      "1|Hide ads": {"enabled": true, "options": {}},
      "1|Theme": {"enabled": true, "options": {"darkThemeColor": "#0F0F0F"}}
    }
  }
}'
```

Keys come from the `key` field returned by `/patches`. Include every patch you want enabled. Missing keys are reported as `missing_patches` and block the build rather than being silently dropped. New upstream patches follow their default state.

## Settings and Telegram

```bash
pd -X PATCH "$PD/api/settings" -d '{"telegram_enabled": true, "telegram_chat_id": "-100..."}'
pd -X PATCH "$PD/api/settings" -d '{"telegram_token": "123456:..."}'
pd -X POST "$PD/api/settings/telegram/test" -d '{}'
```

Use the UI/API to set the token; never paste a production bot token into a chat message. Per-profile `telegram_json` overrides the global destination:

```json
[{"chat_id": "-1001234567890", "message_thread_id": "7", "label": "builds"}]
```

Cloud Telegram accepts up to 50 MB. If the artifact is larger, the build succeeds and delivery fails with a clear message; configure the optional local Bot API server (`docker compose --profile telegram-local up -d`) and set `telegram_api_base` to `http://telegram-bot-api:8081`.

## Natural-language mappings

- "Check for updates to all my patched Android apps" → `POST /api/actions/check-all`, then summarize profiles with `update_available=true`.
- "Update YouTube using the official Morphe patches" → find the YouTube profile, ensure its source is the official source, `POST /api/profiles/{id}/build`.
- "Add Reddit to my monthly automatic updates" → create or PATCH a Reddit profile with `schedule=monthly`.
- "Show me the available patches for YouTube Music" → `GET /api/profiles/{id}/patches`; summarize names/descriptions/defaults.
- "Change the YouTube target architecture to ARM64" → PATCH `{"arch":"arm64-v8a"}`.
- "Send the latest patched APK to my Telegram channel" → `POST /api/artifacts/{id}/deliver`; if the job has no artifact, explain that a build is required.
- "Tell me why the last build failed" → `GET /api/jobs?profile_id=...&limit=1`, then the job `error` and `/log`.
- "Show me which apps have pending updates" → dashboard/check results.

## Rules

- Use `patchdeck` as the only write path; do not `docker exec` into SQLite.
- Confirm before deleting a profile, source or artifact.
- Do not start a build while one is running for the same profile; use the job queue.
- A successful build does not imply Telegram succeeded; check `deliveries` / the persistent delivery ledger.
- Never delete or rewrite `delivery_history`; it prevents duplicate uploads after a restart or migration.
- Never include API/bot tokens, keystore passwords, or raw APK contents in chat.
- The service is for authorized application modification on Cristian's own devices.
