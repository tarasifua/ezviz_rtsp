# Technical notes

How **Ezviz Cloud with Video** works inside, for anyone reading the code,
building their own UI on top of it, or wondering why it behaves the way it
does. The [README](../README.md) is the user-facing guide; this is the
implementation side of it.

---

## How the live view works

A cloud camera sleeps and never opens an RTSP port, so nothing local can reach
it. The integration does what the phone app does on mobile data: it asks the
EZVIZ cloud to wake the camera and relays the stream.

```
 camera ──(sleeps)──┐
                    │  EZVIZ cloud wakes it on demand
                    ▼
        EZVIZ VTM relay ──► LiveSource (worker thread, pyezvizapi)
                                    │
                  MPEG-PS or RTP  │  detect transport, split/depacketize,
                                  │  optional video/audio AES decrypt
                                    ▼
                              LiveStream (one per camera, shared)
                                    │
                ┌───────────────────┴────────────────────┐
     LiveStreamView (MPEG-TS)                  MJPEG views (live JPEG)
      ├─ HA stream worker ──► HLS (H.264)      ├─ the bundled card (signed URL)
      └─ other apps (go2rtc, Frigate …)        └─ a <img> (stream token, opt-in)
```

The whole stream is opened lazily — the first thing that asks for it starts it,
and it closes after the configurable linger period (10 seconds by default)
after the last reader leaves. MPEG-PS relays are split into packs; RTP relays
are depacketized and muxed back to MPEG-PS. The stream manager then fans the
same camera session out to its readers. Nothing polls a sleeping camera in the
background.

The bundled card reads the integration's **own MJPEG picture view** through a
short-lived **signed URL**, so a link that leaks (or a user you later remove)
cannot keep watching, and the card loads no code from a public CDN — **hls.js
is bundled with the integration** and served from its own path. For a camera
the integration does not stream itself, the card falls back to Home Assistant's
HLS.

**A battery camera can never be left streaming forever.** Any one of these ends
it:

1. The **card** stops the stream when `max_seconds` runs out, and releases the
   reader.
2. The **integration** closes the cloud session shortly after the last reader
   leaves — **10 seconds** by default (changeable under **Configure → Release
   the camera after**; `0` = at once).
3. Even if a client misbehaves entirely, a battery camera is cut off after
   **5 minutes** of one continuous stream (changeable under **Configure →
   Maximum stream duration**); powered cameras are not capped. After the cut,
   new opens are refused for the cool-down (60 s), so a client that reconnects
   at once cannot wake the camera back up before it sleeps.

Every open and close is written to the Home Assistant log
(`Live view of <serial> is streaming` / `… stopped` / `… hit its N s battery
limit`), so you can confirm in the log that the camera actually went back to
sleep.

---

## Snapshots and the card's picture shape

Cloud snapshots are on demand. The camera entity, snapshot button, and card use
the shared snapshot path, which throttles captures per camera (300 seconds by
default for automatic requests). Automatic card snapshots can be disabled;
explicit snapshot requests still use the cloud capture path. A sleeping camera
may return error `2009` while waking, so the capture is retried once after five
seconds. Captured picture URLs are shared with entities through the
`SIGNAL_PICTURE_CAPTURED` dispatcher signal.

Picture dimensions come from the cloud-stored thumbnail, not a new camera
request. `picture.py` parses JPEG SOF markers and stores each camera's shape in
`.storage` (`ezviz_rtsp.picture_shapes`). The dimensions are exposed on camera
entities and by `ezviz_rtsp/devices`; the card also caches them in browser
`localStorage` to size the media box before the next image loads. If a camera's
shape is not known yet, its existing thumbnail is inspected once when the
camera entity is added. This avoids waking a battery camera just to measure its
picture.

---

## How SD-card playback works

The list comes from the cloud's SD index (`/v3/streaming/v2/records`, the
endpoint behind the app's playback timeline): at most 50 recordings per answer,
oldest first, so the integration pages forward through the day. Playback asks
the VTM relay — the same relay as the live view — to stream the chosen interval
from the SD card; the integration collects it as MPEG-PS, converts it with
ffmpeg to an MP4 with the index at the front, and serves it to the card from an
authenticated view that supports range requests (seeking).

The MP4 is kept under `media/ezviz_rtsp/<year>/<month>/<day>/`, so a second play
doesn't wake the camera again. The card reaches the file through a short-lived
signed path, handed out by the websocket command that prepared it.

The card requests H.264 by default and can request HEVC. The integration uses
ffmpeg to create the selected MP4 format; if HEVC playback fails in the card,
it retries the clip as H.264. H.264 works across more browsers, while HEVC
playback depends on browser and platform codec support.

The SD index is in the camera's local time; the integration reads it in Home
Assistant's time zone, so the two should match. A camera with video encryption
on is decrypted with the key saved under **Configure → Verification codes**
(either entered by hand or fetched explicitly from the EZVIZ cloud via
`get_cam_key`, with a two-step verification prompt when the account requires
it). The integration never calls `get_cam_key` in the background during
streaming, because on accounts with 2FA enabled that endpoint triggers EZVIZ to
email a one-time security code on every call.

### Cache and storage

The integration owns the cache, so the card never decides on its own whether to
touch the camera:

- **Today's list** is reused while it is under a minute old (a page reload
  included) and read from the camera only once that minute is over. Only **⟳**
  forces a read.
- A **finished past day** is stored in Home Assistant's `.storage`
  (`ezviz_rtsp.day_lists`) the first time it is read after it ended, so it is
  never read again — even after a restart — and an empty day is kept too. A day
  read only while it was still running is read once more after midnight, since
  its list could still have grown.
- **Switching days quickly** shares the read already on its way (also across
  cards) instead of queueing a camera session per tap, and a failed read is not
  cached, so the next attempt may reach the camera again. A read that was on its
  way when the view was closed is kept when it arrives.
- The calendar's **month dots** come from the cache and the media folder until
  **Check the SD card for this month** is pressed, which is the only part that
  asks the camera. A day opened with recordings is marked and the mark saved in
  `.storage` (`ezviz_rtsp.sd_days`), so its dot is back after a restart.
- A saved MP4's real duration is read from its `mvhd` box to detect clips that
  are clearly shorter than the indexed interval. A short transfer is retried
  with a larger time budget, keeping the longest result; known short clips are
  remembered in `.storage` (`ezviz_rtsp.short_clips`) to avoid repeating a
  futile fetch after restart. Progress reports delivered and expected seconds.
- Permanent clips live in `media/ezviz_rtsp/<year>/<month>/<day>/` and are
  pruned daily according to `recordings_keep_days` (7 days by default; `0`
  keeps them). The card can set `keep: false` to play a temporary copy under
  the system temp directory; temporary clips expire after two hours.

### Error codes and retries

- **2009** ("device network exception"): a sleeping camera often answers the
  first SD search or snapshot this way while it wakes. The integration asks
  once more after 5 seconds.
- **2004** (no recordings in the window): read as an empty day, not an SD-card
  failure.
- **5405** (another viewer, or a session the relay is still releasing): retried
  twice, two seconds apart, before the card reports that the camera refused to
  play the recording.

A camera serves **one cloud session at a time**, so the integration holds the
live start and the downloads on the same per-camera lock. A clip that had to
wait behind another download checks for a live view again once it gets its turn,
so it refuses with the same message instead of fighting a stream someone started
meanwhile.

### WebSocket API

The integration registers seven commands for the bundled card and other UIs:

| Command | Data | Returns |
|---|---|---|
| `ezviz_rtsp/devices` | — | Camera metadata, picture dimensions, and signed card MJPEG URLs |
| `ezviz_rtsp/live/stop` | `serial` | Stops the shared live session immediately |
| `ezviz_rtsp/live/status` | `serial` | Whether live start is waiting for an SD operation |
| `ezviz_rtsp/recordings` | `serial`, optional local `date` (`YYYY-MM-DD`), optional `refresh` | Day list, newest first, with local start time and duration |
| `ezviz_rtsp/recording/days` | `serial`, `month` (`YYYY-MM`), optional `scan` | Calendar days from local media and SD index/cache; `scan` queries the camera |
| `ezviz_rtsp/recording/progress` | `serial`, `begin`, `end`, optional `format` | Active download/conversion stage, received/expected seconds, attempt, elapsed time |
| `ezviz_rtsp/recording/clip` | `serial`, `begin`, `end`, optional `format` (`h264` default, or `hevc`), optional `keep` (default `true`) | Signed MP4 URL, selected format, and whether the file was saved permanently |

The camera entity also exposes a `download_recording` service. It downloads the
latest indexed recording, stores it in the media folder, and emits
`SIGNAL_RECORDING_DOWNLOADED` so the latest-recording sensor can update.

---

## Instant push notifications (channel-99)

EZVIZ's cloud push uses the channel-99 protocol implemented by the bundled
`pyezvizapi` (`MQTTClient` + LBS handshake):

- **Durable token storage (`tokens.py`):** Full account tokens (including the
  32-character hex `feature_code`, `push_profile`, `service_urls`, and
  `push_state` device/master keys) are stored atomically in a private Home
  Assistant `Store` (`ezviz_rtsp.tokens.<entry_id>`). `TokenStore.save_from_worker()`
  persists updates synchronously from `pyezvizapi`'s background thread before
  the handshake advances, avoiding Home Assistant's delayed config-entry writes.
- **Login & reauth (`config_flow.py`):** New logins and reauth use
  `EzvizClient.enable_channel99()`, preserving the same generated `feature_code`
  across the 2FA verification step. Right after a fresh login/reauth that already
  minted a session and `service_urls`, setup skips a redundant immediate
  `refresh_credentials` call before push registration; subsequent restarts and
  reloads refresh normally. Legacy entries without `push_profile` keep polling
  while triggering `entry.async_start_reauth(hass)`.
- **Lifecycle & resilience (`push.py`):** `EzvizPushManager` starts
  `client.get_mqtt_client().connect()` in an executor after platforms and devices
  are registered, monitors `raise_if_failed()`, retries transient errors without
  affecting polling, retries initial `/v3/push/token` registration once after
  15 seconds if rejected before `push_state` exists, and triggers reauth on
  session-expired fatal errors.
- **Dispatch & entities (`coordinator.py`, `event.py`, `push.py`):** Incoming
  pushes on the MQTT thread are validated for consistent device serials and
  copied onto the HA event loop:
  - **Alarms, calls & leave messages:** CSV alarm pushes (`channel_type == 1`),
    doorbell leave messages (`channel_type == 2`), and doorbell/peephole call
    pushes (`channel_type == 14`, using `normalize_intercom_call()` for
    incoming calls with fallback to `soundType == 2701` / `doorbell_ring`) are
    normalized, merged into coordinator state, enriched with `device_id`, and
    fired as `ezviz_rtsp_push_event`. Event-entity triggers are deduplicated by
    `msgId`/`calling_id`/`leave_id` and dispatched via `SIGNAL_PUSH_ALARM`
    (`EzvizAlarmEvent`: `alarm`, `ring`, `lock_unlocked`, `leave_message`) and
    `SIGNAL_DOORBELL_EVENT` (`EzvizDoorbellEvent`: `ring`, for `BDoorBell`,
    `CatEye`, and cameras advertising doorbell capabilities).
  - **Device & system messages (`channel_type` 3 & 4):** Enriched with
    `device_id` and emitted on `ezviz_rtsp_push_event` without triggering
    alarm or motion state.
  - **Device status (`devStatus`):** Parsed via `pyezvizapi`'s
    `normalize_switch_status_event()`, `normalize_defence_setting_event()`, and
    `normalize_lock_status_event()`. Switch and defence updates merge silently
    into coordinator state so HA switches, lights, and camera motion-detection
    flags update immediately without spamming `ezviz_rtsp_push_event`; v3
    `lock_status` reports emit `ezviz_rtsp_push_event` with normalized raw
    `lock_status` codes.

---

## The bundled pyezvizapi

This integration needs a modern **`pyezvizapi` (3.x)** for SD-card playback
over the cloud relay and channel-99 instant push notifications, while Home
Assistant's built-in EZVIZ integration pins 1.x. Home Assistant installs every
integration's Python requirements into one environment, so it can hold only one
version of a package — and a custom integration that requires a version the
built-in one rules out is exactly what hassfest flags:

```
[REQUIREMENTS] Requirement pyezvizapi==3.0.0 is incompatible with
pyezvizapi==1.0.5.0, which Home Assistant depends on.
```

To avoid that, this integration **ships its own copy** of `pyezvizapi` 3.0.0
inside `custom_components/ezviz_rtsp/pyezvizapi/` and imports it from there. It
does **not** list `pyezvizapi` in its `requirements`, so Home Assistant never
installs or replaces it, and this integration can run next to the built-in
EZVIZ integration — or any other integration that uses `pyezvizapi` — without a
version conflict.

The bundled copy is the upstream package **unchanged**, except that its internal
imports point at the bundled location (only the import lines are rewritten;
logger names, docstrings and thread names are left alone). Its own runtime
dependencies (`paho-mqtt`, `pycryptodome`, `tzdata`, `xmltodict`) are listed in
the manifest and installed normally; `requests` and `cryptography` come with
Home Assistant. `pyezvizapi` 3.0.0 requires Python 3.13+ (Home Assistant
2026.10+ runs Python 3.14); its optional `[images]` (`PyTurboJPEG` /
`libturbojpeg` for vertically stacked multi-lens JPEG splitting) and
`[streaming]` (`av`) extras are not used by this integration.

To update the library, run **`scripts/vendor_pyezvizapi.sh <version>`**: it
fetches that release from PyPI, drops it in, and rewrites its import root (pass
a path to an already-unpacked folder instead of a version to copy that). After
running it, review the diff, bump `DEFAULT_VERSION` in the script and the
version named in `docs/TECHNICAL.md`, `docs/PROJECT_MAP.md`, and
`CHANGELOG.md`, then run `ruff check .` and the tests. The script reproduces
the committed tree byte-for-byte when run against the same release.
