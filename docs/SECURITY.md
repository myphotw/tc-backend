# Local secrets and credentials

Google Vision credentials are local-only files. Store the real service-account JSON outside Git, for example at `config/secret/google-vision.json`, and point `GOOGLE_VISION_CREDENTIAL` in `.env` to that path.

To configure a development machine:

1. Copy `config/secret/google-vision.example.json` to a local credential file.
2. Replace every placeholder with credentials obtained from the approved secret-management process.
3. Set `GOOGLE_VISION_CREDENTIAL` in the local `.env` file to that file's path.

Never commit service-account JSON, `.env` files, private keys, certificates, API keys, database passwords, or `MASTER_KEY` values. If a service-account key was committed or shared through Git, chat, CI logs, or a remote repository, revoke and rotate it immediately. Removing a file from the latest tree does not remove it from historical commits; any history rewrite requires separate approval.

## External API credential responsibilities

- `GOOGLE_GEOCODING` and `GOOGLE_PLACES` are Backend server credentials. Their
  environment fallback is `GOOGLE_API_KEY`; `GOOGLE_MAP_API_KEY` is retained
  only as the existing Settings compatibility alias.
- `WEATHER` falls back to `WEATHER_API_KEY` and is used only by the Backend
  OpenWeatherMap client.
- `ASTROMETRY` falls back to `ASTROMETRY_API_KEY` and means an Astrometry.net
  API key, not an AstronomyAPI Application ID or Secret.
- Google Maps Android/iOS SDK keys remain client deployment credentials. The
  Backend does not store, return, or provision them.
- Google Vision continues to use the local service-account file referenced by
  `GOOGLE_VISION_CREDENTIAL`; Vision JSON must not be stored in
  `common_api_keys`.

`common_api_keys` has priority over environment fallbacks when an enabled row
exists. Key values are encrypted at rest and are decrypted only inside the
Backend `KeyResolver`. List/create/update responses contain configuration
metadata and `****`, never ciphertext or plaintext.

Provider query strings, response bodies, session credentials, and API keys must
not be included in logs or public errors. Readiness endpoints expose only
configured/source booleans. Vision readiness does not expose the credential
filesystem path.

## Backend Bearer authentication

Set `TC_BACKEND_AUTH_TOKEN` to protect every `/api/*` endpoint, including API
key administration, upload and job polling, Gallery, Changes, monitoring,
AstroJournal records, and external-provider proxy endpoints. The informational
root endpoint is protected as well. Clients send:

```http
Authorization: Bearer <TC Backend token>
```

`GET /health` and `GET /db-test` remain public for Docker/NAS diagnostics and
return only minimal status data. The detailed `/api/common/health`, readiness,
and capabilities endpoints are protected. Authentication failures return `401`
with `WWW-Authenticate: Bearer`; token values and Authorization headers are
never logged or returned.

For existing LAN development, an unset or blank token leaves authentication
disabled and emits a startup warning. This compatibility mode is not safe for
Internet exposure. Generate a strong secret on the deployment host, for example:

```shell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Store only the generated value in the NAS `.env` as
`TC_BACKEND_AUTH_TOKEN=<generated secret>`. Rotate it if the value is exposed.
The repository `.env.example` intentionally contains an empty placeholder.
The bundled Folder Watcher reads the same environment variable and adds the
Bearer header without logging it.

### KBL app read access

Set the optional `KBL_APP_READ_TOKEN` in the server's private environment to
a separate, randomly generated value. A nonempty app token requires a nonempty
`TC_BACKEND_AUTH_TOKEN` with a different value; the application rejects an
unsafe configuration at startup. An unset or blank app token disables app access.

Over HTTPS, the app sends `Authorization: Bearer <KBL app read token>` for
`GET /api/kbl/seasons`, `/api/kbl/teams`, `/api/kbl/games`, and
`/api/kbl/standings` only. `/api/kbl/sync-status` and the common backend's
protected routes still require the administrator token. Do not put the administrator
token in the app. If the app token is exposed, replace it in the server and
app configurations; there is no automatic token refresh.

### KBL app device registration

Set `KBL_APP_DEVICE_TOKEN` to a separate randomly generated secret to enable
`PUT /api/kbl/device-installations/current`. It must differ from both
`TC_BACKEND_AUTH_TOKEN` and `KBL_APP_READ_TOKEN`, and administrator auth must be
configured to prevent unauthenticated LAN mode. Only the device token is accepted
on this route. Leave it blank to disable writes. Use HTTPS and keep bearer
tokens out of source control and request logs. The shared device token grants
access to the registration route, not per-device authentication; `device_id`
and FID are identifiers, not credentials.

### KBL Firebase Cloud Messaging

KBL uses a separate service account for the Firebase project `kblnoty`.
Keep its JSON outside the repository and Docker build context. On NAS,
`docker-compose.nas.yml` binds
`/volume1/Server/Secrets/KBLFirebase/kbl-fcm-sender.json` to
`/run/secrets/kbl-fcm-service-account.json` read-only on `backend` only.
Keep host permissions at `0600` and verify the container user can read the
file without making it more broadly readable. The bind does not create a
missing source directory; provision the file before creating the NAS Backend.
Do not set the FCM path in the shared NAS `.env`; Compose already injects
`KBL_FCM_SERVICE_ACCOUNT_FILE` for Backend only. Neither the Google Vision
mount nor `GOOGLE_APPLICATION_CREDENTIALS` is changed by this setup.

For local development the FCM path may be unset. The Backend does not load
Firebase or read the key at startup. Use the internal interface
`app.kbl.fcm.send_to_installation(installation_id, *, title=None, body=None, data=None)`
with the latest FCM-registered Firebase Installation ID (FID) for the target
app instance. It initializes one named Firebase app per process and returns
the FCM message ID. `build_message(installation_id, ...)` sets `Message.fid`
only; there is no registration-token fallback. A non-string, empty or
whitespace/control-containing ID is rejected as `FCM_INVALID_INSTALLATION_ID`.
The sender does not verify registration until FCM processes the send.

For Android integration, submit the FID from FCM's
[`onRegistered(installationId)` callback](https://firebase.google.com/docs/cloud-messaging/android/get-started#implement_the_onregistered_callback)
through the device registration endpoint whenever the callback fires, using
the same app-generated `device_id` for the same device. The endpoint refreshes
the registration and replaces the previous FID when it changes. Send callers
must pass the current stored FID; the sender itself does not store or refresh it.
There is no public send endpoint or built-in scheduler. The optional durable
one-shot jobs are documented in [KBL_API_NOTES.md](KBL_API_NOTES.md#경기-알림-1회-작업-기본-비활성화).

For internal dispatch, `app.kbl.game_notifications.send_game_event_to_favorite_devices()`
selects a snapshot of devices with notifications enabled and either game team in
their favorites. It sends `GAME_STARTED` or `GAME_ENDED` as an FCM **data-only**
message, with the keys `type`, `game_id`, `game_date` (ISO date), `title`, and
`body`, so Android's `onMessageReceived()` can refresh widgets. Use a stable
game ID (including the season when needed for uniqueness). The caller owns the
DB session. Per-event start/end preferences are not yet synced to the server;
only the global notification flag and favorite teams are applied.

`app.kbl.fcm.send_to_installations()` keeps the first occurrence of each FID
and sends groups of up to 500. Counts are for unique targets; each failure
reports its zero-based index in the original input and a normalized code.
An empty list sends nothing; malformed FID input is rejected before any
send. A batch-level error marks that batch failed but does not stop later
batches. Success means FCM accepted the message, not that Android received
it. If there is no provider response, delivery is unconfirmed, not proof of
non-delivery. This multicast helper does not retry, deduplicate across calls,
or delete registrations. The separate outbox dispatcher can retry only a
confirmed quota rejection according to the bounded delivery policy.
The pinned SDK's KBL-only synchronous FCM session disables HTTP replay and
fails closed if the SDK transport cannot be verified. Outbox messages also
carry an Android TTL bounded by the event's remaining lifetime.

Initialization alone does not verify remote IAM permissions. On failure the
module reports a fixed error code and the exception type, without logging
the payload, key or FID. Restart the Backend with the new bind-mounted file
after rotating the key.

## External NAS topology

The supported external route is:

```text
Internet :8443
  -> Synology HTTPS Reverse Proxy
  -> http://127.0.0.1:8000
  -> tc-backend Bearer authentication
```

Expose only TCP 8443 over HTTPS. Do not forward external TCP 8000 directly to
the Backend and do not expose NAS SSH port 22. Keep the NAS firewall enabled,
protect API-key/admin endpoints with the same strong token, and retain all
provider credentials server-side. Bearer authentication does not trust client
IP or `X-Forwarded-*` headers and does not replace HTTPS.
