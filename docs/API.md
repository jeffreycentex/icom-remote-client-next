# Icom Remote control API (v1)

A small HTTP/JSON interface for schedulers and scripts, such as
[FLDigi Net Scheduler](https://github.com/jeffreycentex/fldigi-net-scheduler).
It is the [KiwiSDR Remote API v1](https://github.com/jeffreycentex/kiwisdr-remote/blob/main/docs/API.md)
cut down to what makes sense for your own radio. With it, a program can:

- connect and disconnect using the radio address and credentials saved in the window (credentials are never sent over HTTP)
- read the app's status: connection, radio, frequency/mode, S-meter, recording, digital decoder, FLAMP, and audio state
- set the frequency and mode
- start and stop recordings of the received audio
- start, stop, and configure the built-in digital-mode decoder (and capture decoded text logs)
- configure and clear FLAMP reception
- adjust receive DSP filters and mute speaker playback without interrupting recording or decoding

**Credentials stay in the window:** `POST /api/v1/connect` takes an empty `{}`
body and connects using the radio address, user name, and Keychain/Credential
Manager password already configured in the window. Session limits and periodic
resets (Kiwi etiquette) are not used for your own radio.

**Control only; transmit is untouched.** The API has no PTT endpoint, and
enabling it changes nothing about transmitting: the PTT button, the armed
space bar and rigctld `T 1` (WSJT-X, fldigi) work exactly as without it. The
one interaction is the other way round: an API `/tune` is refused while the
radio is on the air, so a scheduler can't move the frequency mid-transmission.

The window shows every change the API makes, and the API sees every change
made in the window, on the radio or through rigctld.

rigctld (port 4532) still does CAT and PTT for WSJT-X and fldigi. The API adds
recording and a status a scheduler can poll.

## Enabling it

In the window's *Remote control API* box, tick **Enable on 127.0.0.1**
(default port 7373, the same as KiwiSDR Remote, so a scheduler needs no
change; give one of the two apps another port if you run both). A token is
optional.

The base URL is `http://127.0.0.1:7373/api/v1`.

## Conventions

- Request and response bodies are JSON. **POST requests must send `Content-Type: application/json`**, even with an empty body (`{}`).
- Every response has `"ok": true` or `"ok": false`. Errors also carry `{"error": {"code": "...", "message": "..."}}`. The `code` values are stable; the `message` is for people.
- Frequencies are in Hz (`freq_hz`). `/tune` also accepts `freq_khz`. Times are in seconds.
- New fields may appear in v1 responses; clients should ignore keys they don't know.

| HTTP | `error.code` | When |
|---|---|---|
| 400 | `bad_request`, `bad_json` | missing or invalid parameter, frequency outside the radio's range, unsupported mode, malformed JSON |
| 401 | `unauthorized` | a token is configured, and the request's token is missing or wrong |
| 403 | `forbidden_host` | the `Host` header isn't `localhost`, `127.0.0.1` or `[::1]` |
| 404 / 405 | `not_found`, `method_not_allowed` | unknown path (including `/connect` and `/disconnect`), or wrong HTTP method |
| 409 | `conflict` | a recording is already running |
| 409 | `not_connected` | `/tune` while not connected, or the radio is in standby |
| 409 | `transmitting` | `/tune` while the radio is transmitting or the antenna tuner is tuning |
| 413 / 415 | `too_large`, `unsupported_media_type` | the body is over 64 KB, or isn't JSON |
| 500 | `io_error`, `internal_error` | the file can't be written, or an unexpected error |

## Endpoints

### `GET /api/v1`
API information: `api` (`"icom-remote"`), `api_version` (`1`), `app_version`,
`endpoints`, `capabilities` (`connect`, `tune`, `record`, `data`, `flamp`,
`dsp`, `audio`, `tx`), and `data_modes` (the canonical digital mode tokens
supported by this client).

Clients shared across Icom Remote, KiwiSDR Remote, and other compatible
receivers should inspect `endpoints` or `capabilities` rather than hardcoding
app names.

### `GET /api/v1/status`
```json
{
  "ok": true,
  "app_version": "2.1",
  "state": "connected",
  "connected": true,
  "server": "192.168.1.50:50001",
  "last_error": null,
  "radio": {"name": "IC-7300MK2", "civ_address": "B6h"},
  "power": "on",
  "tune": {"freq_hz": 7074000, "mode": "USB-D", "data": true, "filter": 1, "passband": 3000},
  "s_meter_dbm": -79.0,
  "s_meter": "S8",
  "transmitting": false,
  "session": null,
  "recording": {
    "active": true, "path": "/Users/me/Music/IcomRemote/Texas-Net_20261027T010000Z.wav",
    "seconds": 1820.4, "gap_seconds": 0.0, "waiting_for_audio": false,
    "max_seconds": 3600, "remaining_s": 1779
  },
  "audio_output": true,
  "audio": {"output": true, "muted": false},
  "data": {
    "active": true, "state": "receiving", "mode": "CONTESTIA-4-250",
    "sweetspot_hz": 1500.0, "squelch": true, "threshold": 20,
    "quality": 64, "log_path": null
  },
  "flamp": {
    "directory": "/Users/me/Documents/IcomRemote/Received",
    "auto_save": true,
    "transfers": []
  }
}
```

| `state` | Meaning |
|---|---|
| `idle` | not connected |
| `connecting` | first connection attempt in progress |
| `connected` | logged in to the radio |
| `reconnecting` | the link dropped, retrying |
| `failed` | gave up; `last_error` says why (bad user name or password) |

`power` is `on`, `standby` (network up, radio off) or `null` when not connected.
`tune` and the S-meter are `null` unless connected and powered on; the S-meter
is also `null` while transmitting. `s_meter_dbm` assumes S9 = -73 dBm (HF).
`session` is always `null` here (KiwiSDR Remote fills it).

### `POST /api/v1/connect`
Connect to the radio using the address, user name, and password already saved
in the window. Accepts `{}` or `{"wait": seconds}` (`0`–`60`, default `0`;
sending `host`, `server`, `user`, or `password` is rejected with `400 bad_request`).
Returns `409 not_configured` if no radio address/user is configured in the window.
- Without `wait`, returns `202` immediately (or `200` if already connected).
- With `wait`, waits up to `wait` seconds and returns `200` (connected),
  `502 connect_failed` (login/connection failed), or `504 timeout` (still trying).

### `POST /api/v1/disconnect`
Disconnect from the radio. Safe to call when already disconnected
(`was_connected: false`).

### `POST /api/v1/tune`
Any combination of `freq_hz` or `freq_khz` (number), `mode` and `passband`.
Returns `{"tune": {...}}` as in `/status`.

| `mode` | Radio |
|---|---|
| `PKTUSB`, `PKTLSB`, `PKTAM`, `PKTFM`, `USB-D`, `LSB-D`, `AM-D`, `FM-D` | USB-D, LSB-D, AM-D, FM-D |
| `USB`, `LSB` | USB-D, LSB-D by default; plain USB/LSB if *Plain USB/LSB from rigctl or the API selects USB-D/LSB-D* is unticked (one setting for both) |
| `AM`, `SAM`, `FM` | AM, AM, FM |

- `passband` is accepted and ignored: the radio keeps its selected filter
  (FIL1/2/3). The reply's `passband` is that filter's width.
- Needs a connected, powered-on radio (`409 not_connected` otherwise). The
  request is checked first and nothing is changed when any part is invalid.
- **Refused with `409 transmitting`** while the radio transmits (from any
  source, including its own PTT) or the tuner is tuning. The check and the
  change are made together, so a key-down can't come in between.

### `POST /api/v1/record/start`
| Field | Type | |
|---|---|---|
| `path` | string | full file path. It must end in `.wav`, or have no extension, in which case `.wav` is added |
| `dir` | string | folder; the default is the window's recording folder |
| `name` | string | file name template, used when `path` isn't given. Fields: `{date}` (YYYYMMDD, UTC), `{time}` (HHMMSSZ), `{freq_khz}`, `{mode}` (e.g. `USB-D`), `{radio}` (e.g. `IC-7300MK2`), `{server}` (the radio's address). Default `icom_{date}T{time}_{freq_khz}kHz_{mode}` |
| `max_seconds` | number | stop automatically after this much wall-clock time. Recommended, so a recording ends even if the scheduler never sends stop |

- Existing files are never overwritten: `_1`, `_2`, … is appended instead.
- Characters other than letters, digits and `._+-` in a name are replaced with `_`.
- The response gives the actual path.
- The API records WAV only (16-bit mono, 48 kHz). The window can also record M4A.

A recording can start before the app is connected; it waits for audio. If
audio stops mid-recording because the connection dropped or the radio went to
standby, **silence is inserted for the gap** when audio returns (at most
30 min per gap), so a position in the file still matches the clock.
`gap_seconds` reports how much was inserted. Disconnecting in the window does
not stop a recording.

### `POST /api/v1/record/stop`
Returns `{"was_recording": bool, "recording": {"active": false, "path", "seconds", "gap_seconds", "reason"}}`.
If nothing was recording, `was_recording` is `false` and the call still
returns `ok`, so it is safe to call unconditionally.

## Standardized Digital Mode Names

Across Icom Remote, KiwiSDR Remote, and other compatible clients, digital
modes use **canonical uppercase hyphen-separated tokens** with no spaces or
slashes:

| API token | Modem | Occupied width |
|---|---|---|
| `AUTO` | Auto (RSID detection) | varies |
| `MFSK16` | MFSK-16 | 250 Hz |
| `MFSK32` | MFSK-32 | 500 Hz |
| `MFSK64` | MFSK-64 | 1000 Hz |
| `CONTESTIA-4-250` | Contestia 4/250 | 250 Hz |

- Requests match case-insensitively (`mode.strip().upper()`) against this
  exact set; unknown names return `400 bad_request`.
- Responses always return the canonical uppercase token.
- Future modes follow the same rule (`<FAMILY>-<PARAM>-<PARAM>`, e.g.,
  `OLIVIA-8-500`, `THOR22`).

### `POST /api/v1/data/start`
Start (or switch) the built-in digital-mode decoder in a single call.

| Field | Type | Default | Meaning |
|---|---|---|---|
| `mode` | string | *(required)* | Canonical digital mode token (`AUTO`, `MFSK16`, `MFSK32`, `MFSK64`, `CONTESTIA-4-250`) |
| `sweetspot_hz` | number | `1500` | Audio center frequency in Hz (must keep the mode's occupied width inside 0–3000 Hz) |
| `squelch` | boolean | `true` | Enable modem squelch |
| `threshold` | integer | `20` | Squelch threshold (`0`–`100`) |
| `log_path` | string | `null` | Optional `.txt` path to save decoded RX text (exclusive creation; never overwrites) |
| `log_dir` | string | `null` | Folder for a templated `.txt` transcript when `log_path` isn't given |
| `log_name` | string | `null` | Filename template for the `.txt` transcript (same placeholders as `/record/start`) |

Returns `{"ok": true, "data": {...}}` matching the `data` object in `/status`.
If decoding is already active, it cleanly restarts with the new mode and
sweetspot.

### `POST /api/v1/data/stop`
Stop digital decoding and close any active transcript file.
Returns `{"ok": true, "was_active": bool, "data": {...}}`. Safe to call when
decoding is already stopped.

### `POST /api/v1/data/squelch`
Adjust modem squelch live without restarting the decoder.
Give `squelch` (boolean) and/or `threshold` (integer `0`–`100`).
Returns `{"ok": true, "data": {...}}`.

### `GET /api/v1/data/text`
Poll recent decoded text from a bounded in-memory ring (up to 64 KB).
Optional query parameter `?since=<seq>` returns only text decoded after
character offset `seq`:

```json
{"ok": true, "seq": 142, "text": "DE NCS CHECK-IN\n", "truncated": false}
```

### `POST /api/v1/flamp/configure`
Configure FLAMP reception (e.g., to route auto-saved files into a per-net
folder before a net starts). Give `dir` (string) and/or `auto_save` (boolean).
Returns `{"ok": true, "flamp": {"directory", "auto_save", "transfers"}}`.

### `POST /api/v1/flamp/clear`
Clear FLAMP transfer state. Pass `{"id": "63EF"}` to clear one transfer, or
`{}` to clear all transfers. Returns `{"ok": true, "flamp": {...}}`.

### `POST /api/v1/dsp`
Configure receive DSP filters (any subset of fields):

| Field | Type | Scope |
|---|---|---|
| `bandpass_enabled` | boolean | Computer custom bandpass filter |
| `bandpass_center` | number | Bandpass center frequency (Hz) |
| `bandpass_width` | number | Bandpass width (Hz) |
| `notch_enabled` | boolean | Computer manual audio notch |
| `notch_center` | number | Audio notch center frequency (Hz) |
| `notch_width` | number | Audio notch width (Hz) |
| `nr` | boolean | Radio Noise Reduction (when connected & supported, e.g., IC-7300MK2) |
| `nb` | boolean | Radio Noise Blanker (when connected & supported) |
| `manual_notch` | boolean | Radio Manual Notch (when connected & supported) |

Returns `{"ok": true, "dsp": {...}}`.

### `POST /api/v1/audio`
Mute or unmute local speaker/monitor playback without affecting WAV
recording, Data decoding, or FLAMP reception (useful for unattended scheduled
nets):

```json
{"mute": true}
```

Returns `{"ok": true, "audio": {"output": true, "muted": true}}`.

### `GET /api/v1/audio/clip`
Capture a bounded mono 16-bit PCM **`audio/wav`** clip directly over HTTP
(ideal for AI/speech transcription, signal diagnosis, or quick snapshots).

| Query param | Default | Meaning |
|---|---|---|
| `seconds` | `10` | Duration in seconds (`0.5`–`60`) |
| `source` | `recent` | `recent` returns up to the last `seconds` from a 60 s in-memory ring buffer immediately; `live` records the next `seconds` |
| `raw` | `false` | `true` = pre-DSP audio (for digital tone/RSID analysis); `false` = post-DSP audio |
| `rate` | `48000` | Sample rate in Hz: `8000`, `16000`, `24000`, or `48000` |

### `GET /api/v1/audio/stream`
Live continuous mono 16-bit PCM **`audio/wav`** stream (44-byte streaming
WAV header followed by real-time PCM chunks). Supports `?raw=true|false` and
`?rate=8000|16000|24000|48000`. Up to 4 concurrent listeners are allowed;
slow clients drop frames rather than stalling radio audio.

```bash
# Grab the last 15 seconds at 16 kHz for speech/AI analysis:
curl -s 'http://127.0.0.1:7373/api/v1/audio/clip?seconds=15&rate=16000' -o recent.wav

# Listen or pipe the live stream:
ffplay -nodisp 'http://127.0.0.1:7373/api/v1/audio/stream'
```

## Security

The API is reachable only from this computer:

- It binds to `127.0.0.1`.
- With a token configured, every request needs `Authorization: Bearer <token>` (or `X-Api-Token: <token>`).
- POST requests must be `application/json`. A web page can't send that to another site without a CORS preflight, and the API never approves one, so a page in your browser can't drive the app.
- The `Host` header must be a loopback name. This blocks DNS-rebinding attacks.
- It has no endpoints for PTT, connecting, power ON/OFF or DATA MOD.

## Command-line client

```bash
python run_icomremote.py ctl status
python run_icomremote.py ctl connect
python run_icomremote.py ctl disconnect
python run_icomremote.py ctl tune --khz 7074 --mode USB-D
python run_icomremote.py ctl record-start --name "{date}_texas_net" --max-seconds 5400
python run_icomremote.py ctl record-stop
python run_icomremote.py ctl data-start --mode CONTESTIA-4-250 --sweetspot 1500 --log-name "{date}_texas_net"
python run_icomremote.py ctl data-squelch --on --threshold 15
python run_icomremote.py ctl data-text --since 0
python run_icomremote.py ctl data-stop
python run_icomremote.py ctl flamp-configure --dir ~/Nets/TexasNet --auto-save
python run_icomremote.py ctl flamp-clear
python run_icomremote.py ctl audio --mute
python run_icomremote.py ctl audio-clip --seconds 15 --rate 16000 --out recent.wav
```

It takes `--host`, `--port` and `--token`; the token can also come from
`$ICOMREMOTE_API_TOKEN`. It prints the JSON response and exits with `0` (ok),
`1` (the API reported an error) or `2` (the app couldn't be reached).
(Built apps don't include it yet; run it from the source tree, or use curl.)

## Using it from Python

`icomremote/ctl.py` contains `ApiClient`, which depends only on the standard
library. KiwiSDR Remote's `ApiClient` works too, for the endpoints above.

```python
from icomremote.ctl import ApiClient

icom = ApiClient()                                   # 127.0.0.1:7373, token=None
icom.tune(freq_khz=7110, mode="LSB")                 # skip if fldigi tunes via rigctld
code, r = icom.record_start(name="{date}_texas_net", max_seconds=90 * 60)
print("recording to", r["recording"]["path"])
# ... at the end of the net:
icom.record_stop()
```

```bash
curl -s localhost:7373/api/v1/status
curl -s -X POST -H 'Content-Type: application/json' \
     -d '{"freq_khz":7110,"mode":"LSB"}' localhost:7373/api/v1/tune
```

**FLDigi Net Scheduler:** point its Remote API at this app and leave the
row's SDR setting off (there is no `/connect`); tuning and recording work as
with KiwiSDR Remote. Connect to the radio in the window before the net starts.
