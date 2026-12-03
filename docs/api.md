# REST API notes

Base URL: `http://127.0.0.1:3180`. The API is JSON; mutations use `Content-Type: application/json`.

## Authentication

Every endpoint except `GET /api/health` requires:

```http
Authorization: Bearer <api_token>
```

`X-API-Token` is accepted as an alternative. The token is in `data/api_token` on first run (or `PATCHDECK_TOKEN`). Rotating it with `POST /api/settings/token` invalidates all clients.

Errors:

```json
{"error": {"code": "busy", "message": "A job is already running for this profile"}}
```

Common statuses: `400` validation, `401` auth, `404` not found, `409` busy/conflict, `413` upload too large, `502` upstream/source/Telegram failure.

## Jobs

`POST` actions return `202 {"job_id": N}`. Jobs are processed one at a time.

```json
{
  "id": 42,
  "kind": "build",
  "status": "success",
  "app_version": "9.30.53",
  "bundle_version": "Morphe Patches v2.4.0",
  "fingerprint": "…",
  "artifact_id": 7,
  "error": null,
  "result": {"artifact": {"filename": "…apk", "size": 78915459, "sha256": "…"}},
  "deliveries": []
}
```

Statuses: `queued`, `running`, `success`, `skipped`, `failed`. A skipped build means the deterministic fingerprint matched the last successful build; not an error.

## Profiles

`POST /api/profiles` accepts:

```json
{
  "name": "YouTube",
  "package": "com.google.android.youtube",
  "source_ids": [1],
  "channel": "stable",
  "pinned_version": null,
  "arch": "arm64-v8a",
  "provider_order": "archive_org,apkpure",
  "manual_apk_url": "",
  "patch_mode": "default",
  "patch_selection": {"version": 1, "patches": {}},
  "schedule": "monthly",
  "schedule_time": "04:00",
  "schedule_cron": "",
  "timezone": "Europe/Rome",
  "telegram_json": [],
  "retention_count": 3,
  "retention_days": 180,
  "allow_experimental": false,
  "enabled": true
}
```

`PATCH` accepts any subset. `patch_selection.patches` keys are `"<source_id>|<patch key>"`; read keys from `GET /api/profiles/{id}/patches`.

## Sources

`POST /api/sources` accepts `name`, `kind` (`github`, `gitlab`, `metadata`, `local`), `url`, `channel`, `pinned_version`, `trusted`, `enabled`. It creates the source and queues a refresh job. Local `.mpp`/`.rvp` bundles can be uploaded to `POST /api/sources/upload` with a raw body and `X-Filename` header.

Refresh and bundle parsing can take a minute; both `POST /api/sources` and `POST /api/sources/{id}/refresh` are asynchronous. Poll the returned `job_id`.

## Uploads

`POST /api/uploads` takes a raw APK/APKM/XAPK/APKS body and requires `X-Filename` and `Content-Length`. It returns an `upload_id`; pass it to `POST /api/profiles/{id}/build`:

```json
{"upload_id": "…", "force": true}
```

Uploads are validated again by the build pipeline (package, version, ABI, signature).

## Artifacts

`GET /api/artifacts/{id}/deliveries` returns the persistent delivery ledger for an artifact: one row per exact APK SHA-256 and Telegram destination (`chat_id` + optional `message_thread_id`), including `sent`/`failed`/`sending`, attempts and `message_id`. The ledger is stored in SQLite and is included in `data/` backups and migrations.

`GET /api/artifacts/{id}/download` streams the signed APK. `POST /api/artifacts/{id}/deliver` queues a Telegram delivery retry. Failed Telegram delivery never removes the artifact.

## Settings

`GET /api/settings` returns global settings with `telegram_token_set` instead of the token. `PATCH` accepts `telegram_token` (write-only), `telegram_enabled`, `telegram_chat_id`, `telegram_topic_id`, `telegram_api_base`, `providers`, `source_refresh_hours`, `max_download_mb`, `build_timeout_seconds`, `retention_count`, `retention_days`, `allow_private_urls`, `timezone`, `java_opts` (restart needed).

`POST /api/settings/telegram/test` sends a text message to the configured/default chat. `POST /api/settings/token` returns a new token once; store it immediately.
